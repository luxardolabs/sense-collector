"""Writes kept in memory while InfluxDB takes none, bounded by age and by size."""

import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

from influxdb_client import Point

# What Python keeps beside each held write's own bytes (the objects and the deque slot).
_OVERHEAD = 200


@dataclass(frozen=True, slots=True)
class HeldWrite:
    """One cycle's lines of one time precision, as they go to InfluxDB."""

    lines: bytes
    precision: str
    points: int
    held_since: float

    @property
    def size(self) -> int:
        return len(self.lines) + _OVERHEAD


class HeldWrites:
    """Oldest first. Past either limit the oldest writes are dropped and counted."""

    def __init__(self, max_seconds: float, max_bytes: int) -> None:
        self.max_seconds = max_seconds
        self.max_bytes = max_bytes
        self.points = 0
        self.size = 0
        self._writes: deque[HeldWrite] = deque()
        self._dropped = 0

    def add(self, points: Iterable[Point]) -> None:
        """Hold one cycle's points, each with the time it already carries."""
        lines: dict[str, list[str]] = {}
        for point in points:
            lines.setdefault(str(point.write_precision), []).append(
                point.to_line_protocol()
            )
        now = time.monotonic()
        for precision, group in lines.items():
            text = "\n".join(group).encode()
            self._writes.append(HeldWrite(text, precision, len(group), now))
            self._count(self._writes[-1], 1)
        self._trim()

    def take(self) -> HeldWrite | None:
        """Remove and return the oldest write still within the limits."""
        self._trim()
        if not self._writes:
            return None
        write = self._writes.popleft()
        self._count(write, -1)
        return write

    def put_back(self, write: HeldWrite) -> None:
        """Return a taken write to its place, the oldest."""
        self._writes.appendleft(write)
        self._count(write, 1)
        self._trim()

    def drop_all(self) -> None:
        """Give up what is held."""
        while self._writes:
            self._drop_oldest()

    def pop_dropped(self) -> int:
        """Points dropped since the last call."""
        dropped, self._dropped = self._dropped, 0
        return dropped

    def _count(self, write: HeldWrite, sign: int) -> None:
        self.points += sign * write.points
        self.size += sign * write.size

    def _drop_oldest(self) -> None:
        write = self._writes.popleft()
        self._count(write, -1)
        self._dropped += write.points

    def _trim(self) -> None:
        oldest_kept = time.monotonic() - self.max_seconds
        while self._writes and (
            self.size > self.max_bytes or self._writes[0].held_since < oldest_kept
        ):
            self._drop_oldest()
