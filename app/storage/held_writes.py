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
    """Oldest first. Past either limit the oldest writes are dropped and counted.

    `points` and `size` include the writes taken and not yet settled.
    """

    def __init__(self, max_seconds: float, max_bytes: int) -> None:
        self.max_seconds = max_seconds
        self.max_bytes = max_bytes
        self.points = 0
        self.size = 0
        self._writes: deque[HeldWrite] = deque()
        self._taken: list[HeldWrite] = []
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
            write = HeldWrite("\n".join(group).encode(), precision, len(group), now)
            self._writes.append(write)
            self.points += write.points
            self.size += write.size
        self._trim()

    def take(self, max_bytes: int) -> list[HeldWrite]:
        """The oldest writes, at least one and never past `max_bytes` with more than one, so
        half of what was taken is always fewer; empty when nothing is held. Follow it with
        settle() or put_back()."""
        self._trim()
        size = 0
        while self._writes and (
            not self._taken or size + self._writes[0].size <= max_bytes
        ):
            self._taken.append(self._writes.popleft())
            size += self._taken[-1].size
        return list(self._taken)

    def settle(self) -> None:
        """What was taken is dealt with: let it go."""
        for write in self._taken:
            self._forget(write)
        self._taken = []

    def put_back(self) -> None:
        """Return what was taken to its place, the oldest."""
        self._writes.extendleft(reversed(self._taken))
        self._taken = []
        self._trim()

    def drop_all(self) -> None:
        """Give up what is held."""
        while self._writes:
            self._drop_oldest()

    def pop_dropped(self) -> int:
        """Points dropped since the last call."""
        dropped, self._dropped = self._dropped, 0
        return dropped

    def _forget(self, write: HeldWrite) -> None:
        self.points -= write.points
        self.size -= write.size

    def _drop_oldest(self) -> None:
        write = self._writes.popleft()
        self._forget(write)
        self._dropped += write.points

    def _trim(self) -> None:
        oldest_kept = time.monotonic() - self.max_seconds
        while self._writes and (
            self.size > self.max_bytes or self._writes[0].held_since < oldest_kept
        ):
            self._drop_oldest()
