from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

from app.schemas.events import Event
from app.schemas.history import EventHistory
from app.schemas.keywords import FEATURES
from app.services.facts import FactService
from app.services.validation import EventValidator
from tests.test_engine import EVENTS


def test_indexed_history_preserves_feature_windows_and_key_isolation() -> None:
    validator = EventValidator()
    history = EventHistory()
    current = validator.validate(deepcopy(EVENTS[6]))
    earlier: list[Event] = []
    for index, (offset_seconds, account_id, payee_id, amount) in enumerate(
        ((601, "A-113", "X-771", 101), (600, "A-113", "X-771", 200),
         (300, "A-900", "X-771", 301), (60, "A-113", "X-900", 400)),
        start=1,
    ):
        obj = deepcopy(EVENTS[6])
        at = (current.ts - timedelta(seconds=offset_seconds)).isoformat()
        obj.update(seq=index, ts=at, received_at=at, account_id=account_id, amount=amount)
        obj["counterparty"]["account_id"] = payee_id
        event = validator.validate(obj)
        earlier.append(event)
        history.append(event)

    facts = FactService()
    for spec in FEATURES.values():
        assert facts.feature(spec, current, history) == facts.feature(spec, current, earlier), spec.name
    assert facts.feature(FEATURES["f.out_count_10m"], current, history) == 2
    assert facts.feature(FEATURES["f.payers_60m"], current, history) == 2


def test_history_falls_back_to_sequence_scan_if_timestamps_decrease() -> None:
    validator = EventValidator()
    history = EventHistory()
    for seq in (6, 2, 3):
        history.append(validator.validate(deepcopy(EVENTS[seq])))

    assert [event.seq for event in history.in_window("customer.id", "C-113", 0, 2**63)] == [6, 2, 3]
