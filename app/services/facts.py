from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.schemas.enums import DHAKA_TZ, EventType, MONEY_OUT_TYPES
from app.schemas.events import MISSING, Event, is_json_int, parse_date
from app.schemas.history import EventHistory
from app.schemas.keywords import BUILTIN_FACTS, EVENT_FIELDS, FEATURES, FeatureSpec
from app.schemas.session import NightSession


def _typed(value: Any) -> tuple[str, Any]:
    return (type(value).__name__, value)


class FactService:
    def value(self, name: str, event: Event, session: NightSession) -> Any:
        if name in EVENT_FIELDS:
            return event.direct_value(name.removeprefix("event."))
        if name in BUILTIN_FACTS:
            fact = BUILTIN_FACTS[name]
            if event.type not in fact.applies_to:
                return MISSING
            return self._builtin(name, event, session)
        if name in FEATURES:
            return self.feature(FEATURES[name], event, session.history)
        return MISSING

    def _builtin(self, name: str, event: Event, session: NightSession) -> Any:
        data = event.data
        match name:
            case "account.balance":
                return session.accounts[data["account_id"]].available
            case "txn.hour":
                return event.ts.astimezone(DHAKA_TZ).hour
            case "txn.geo_is_home":
                return data["geo"] == data["customer"]["home_geo"]
            case "txn.amount_pct_of_monthly_avg":
                return data["amount"] * 100 // max(1, data["customer"]["avg_monthly_out"])
            case "counterparty.is_new":
                return data["counterparty"]["first_seen"] is None
            case "counterparty.first_seen_days":
                first_seen = data["counterparty"]["first_seen"]
                if first_seen is None:
                    return MISSING
                seen = parse_date(first_seen)
                assert seen is not None
                return (event.ts.astimezone(DHAKA_TZ).date() - seen).days
            case "counterparty.confirmed_fraud":
                return data["counterparty"]["account_id"] in session.confirmed_fraud_payees
            case "counterparty.mins_since_beneficiary_add":
                payee = data["counterparty"]["account_id"]
                customer = event.customer_id
                for past in reversed(session.history.for_key("customer.id", customer)):
                    if (
                        past.type is EventType.BENEFICIARY_ADD
                        and past.data["beneficiary"]["account_id"] == payee
                    ):
                        return (event.ts_epoch - past.ts_epoch) // 60
                return MISSING
        return MISSING

    def _passes_filter(self, spec: FeatureSpec, past: Event) -> bool:
        if spec.filter is None:
            return True
        path, op, threshold = spec.filter
        value = past.get(path)
        match op:
            case "is_false":
                return value is False
            case "is_true":
                return value is True
            case "gte":
                return is_json_int(value) and value >= threshold
            case "lte":
                return is_json_int(value) and value <= threshold
            case "is_missing":
                return value is MISSING
        return False

    def _qualifies(self, spec: FeatureSpec, candidate: Event, key_value: Any) -> bool:
        if candidate.type not in spec.types:
            return False
        candidate_key = candidate.get(spec.key)
        if candidate_key is MISSING or _typed(candidate_key) != _typed(key_value):
            return False
        return self._passes_filter(spec, candidate)

    def feature(self, spec: FeatureSpec, event: Event, history: EventHistory | Sequence[Event]) -> Any:
        key_value = event.get(spec.key)
        if key_value is MISSING:
            return MISSING
        now = event.ts_epoch
        indexed = isinstance(history, EventHistory)

        if spec.kind in ("latest", "mins_since"):
            candidates = history.for_key(spec.key, key_value) if indexed else history
            for past in reversed(candidates):
                if self._matches(spec, past, key_value, indexed):
                    if spec.kind == "mins_since":
                        return (now - past.ts_epoch) // 60
                    assert spec.value_path is not None
                    return past.get(spec.value_path)
            return MISSING

        assert spec.window_min is not None
        start = now - spec.window_min * 60
        candidates = (
            history.in_window(spec.key, key_value, start, now)
            if indexed
            else (past for past in history if start <= past.ts_epoch <= now)
        )
        matched = [
            past
            for past in candidates
            if self._matches(spec, past, key_value, indexed)
        ]
        if spec.include_current and self._qualifies(spec, event, key_value):
            matched.append(event)

        match spec.kind:
            case "count":
                return len(matched)
            case "distinct":
                assert spec.value_path is not None
                values = {_typed(v) for e in matched if (v := e.get(spec.value_path)) is not MISSING}
                return len(values)
            case "sum":
                return sum(a for e in matched if is_json_int(a := e.get("amount")))
            case "max":
                amounts = [a for e in matched if is_json_int(a := e.get("amount"))]
                return max(amounts) if amounts else MISSING
        return MISSING

    def _matches(self, spec: FeatureSpec, past: Event, key_value: Any, indexed: bool) -> bool:
        if indexed:
            return past.type in spec.types and self._passes_filter(spec, past)
        return self._qualifies(spec, past, key_value)

    def facts_for(self, names: Sequence[str], event: Event, session: NightSession) -> dict[str, Any]:
        return {name: self.value(name, event, session) for name in names}


def reaches_engine(event: Event) -> bool:
    return event.type in MONEY_OUT_TYPES
