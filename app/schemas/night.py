from __future__ import annotations

from typing import Any, NotRequired, TypedDict


class WaveJSON(TypedDict):
    kind: str
    order: list[int]


class DeliveryJSON(TypedDict):
    event: dict[str, Any]
    wave: str
    block: NotRequired[int]
    status: int
    body: dict[str, Any]


class NightFileJSON(TypedDict):
    night: str
    path: str
    waves: list[WaveJSON]
    saved_reference: float | None
    saved_if_answered: float | None
    night_taka: float | None
    deliveries: list[DeliveryJSON]
