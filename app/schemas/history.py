from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from operator import attrgetter
from typing import Final

from app.schemas.events import Event
from app.schemas.keywords import FEATURES

_INDEXED_PATHS: Final = frozenset(spec.key for spec in FEATURES.values())
_TIMESTAMP: Final = attrgetter("ts_epoch")


class EventHistory:
    """Index earlier events by feature key while preserving sequence order."""

    def __init__(self) -> None:
        self._events: dict[tuple[str, str], list[Event]] = {}
        self._last_timestamp: int | None = None
        self._ordered = True

    def append(self, event: Event) -> None:
        timestamp = event.ts_epoch
        if self._last_timestamp is not None and timestamp < self._last_timestamp:
            self._ordered = False
        self._last_timestamp = timestamp

        for path in _INDEXED_PATHS:
            value = event.get(path)
            if isinstance(value, str):
                self._events.setdefault((path, value), []).append(event)

    def for_key(self, path: str, value: str) -> Sequence[Event]:
        return self._events.get((path, value), ())

    def in_window(self, path: str, value: str, start: int, end: int) -> Iterator[Event]:
        events = self.for_key(path, value)
        if not self._ordered:
            yield from (event for event in events if start <= event.ts_epoch <= end)
            return

        first = bisect_left(events, start, key=_TIMESTAMP)
        last = bisect_right(events, end, lo=first, key=_TIMESTAMP)
        for index in range(first, last):
            yield events[index]
