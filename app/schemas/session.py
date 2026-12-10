from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.schemas.enums import DHAKA_TZ, Decision
from app.schemas.events import Event, parse_timestamp
from app.schemas.history import EventHistory
from app.schemas.rules import CompiledRuleset, Ruleset


@dataclass(slots=True)
class AccountState:
    account_id: str
    customer_id: str
    available: int
    frozen: bool = False


@dataclass(slots=True)
class HoldState:
    seq: int
    account_id: str
    amount: int
    internal_to: str | None
    open: bool = True


@dataclass(frozen=True, slots=True)
class StoredResponse:
    payload_key: str
    status: int
    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SessionConfig:
    night_start: datetime
    night_end: datetime
    hold_capacity_per_hour: int
    gap_timeout_ms: int

    @classmethod
    def from_json(cls, obj: dict[str, Any]) -> SessionConfig:
        night_start = parse_timestamp(obj["night_start"])
        night_end = parse_timestamp(obj["night_end"])
        assert night_start is not None and night_end is not None
        return cls(
            night_start=night_start,
            night_end=night_end,
            hold_capacity_per_hour=obj["hold_capacity_per_hour"],
            gap_timeout_ms=obj["gap_timeout_ms"],
        )


def dhaka_hour_key(moment: datetime) -> str:
    return moment.astimezone(DHAKA_TZ).strftime("%Y-%m-%dT%H")


@dataclass(slots=True)
class LiveRules:
    ruleset: Ruleset | None
    compiled: CompiledRuleset | None


@dataclass(slots=True)
class RuleActivation:
    seq: int
    ruleset: Ruleset
    previous: RuleActivation | None
    result: asyncio.Future[CompiledRuleset | None]
    task: asyncio.Task[CompiledRuleset | None] | None = None
    soft_timer: asyncio.TimerHandle | None = None


@dataclass(slots=True)
class PendingEvent:
    event: Event
    payload_key: str
    future: asyncio.Future[tuple[int, dict[str, Any]]]
    deadline: float
    deadline_timer: asyncio.TimerHandle | None = None
    activation: RuleActivation | None = None


@dataclass(slots=True)
class NightSession:
    session_id: str
    config: SessionConfig
    accounts: dict[str, AccountState]
    rules: RuleActivation | None = None
    next_seq: int = 1
    responses: dict[int, StoredResponse] = field(default_factory=dict)
    outstanding: dict[int, PendingEvent] = field(default_factory=dict)
    pending: dict[int, PendingEvent] = field(default_factory=dict)
    ready: deque[PendingEvent] = field(default_factory=deque)
    history: EventHistory = field(default_factory=EventHistory)
    processed: dict[int, Event] = field(default_factory=dict)
    decisions: dict[int, Decision] = field(default_factory=dict)
    holds: dict[int, HoldState] = field(default_factory=dict)
    holds_used_by_hour: dict[str, int] = field(default_factory=dict)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    gap_seq: int | None = None
    gap_timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    worker: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def account_ids(self) -> frozenset[str]:
        return frozenset(self.accounts)
