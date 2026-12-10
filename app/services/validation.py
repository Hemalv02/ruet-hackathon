from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from app.schemas.enums import MONEY_TYPES, ErrorCode, EventType, Rail
from app.schemas.errors import ContractError
from app.schemas.events import (
    ENVELOPE,
    EVENT_SPECS,
    Event,
    FieldSpec,
    event_data,
    is_json_int,
    parse_date,
    parse_timestamp,
)
from app.schemas.session import AccountState


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


class EventValidator:
    def decode(self, raw: bytes | str) -> dict[str, Any]:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes | bytearray) else raw
            obj = json.loads(text, parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ContractError(ErrorCode.MALFORMED_JSON) from None
        if not isinstance(obj, dict):
            raise ContractError(ErrorCode.MALFORMED_JSON)
        return obj

    def parse(self, raw: bytes | str) -> Event:
        return self.validate(self.decode(raw))

    def validate(self, obj: dict[str, Any]) -> Event:
        if problem := self.check_fields(obj, ENVELOPE, ""):
            raise problem

        if "type" not in obj or obj["type"] is None:
            raise ContractError(ErrorCode.MISSING_FIELD, "type")
        if not isinstance(obj["type"], str):
            raise ContractError(ErrorCode.INVALID_FIELD, "type")
        try:
            event_type = EventType(obj["type"])
        except ValueError:
            raise ContractError(ErrorCode.UNKNOWN_TYPE, "type") from None

        if problem := self.check_fields(obj, EVENT_SPECS[event_type], ""):
            raise problem
        if event_type is EventType.SESSION_START:
            if obj["seq"] != 1:
                raise ContractError(ErrorCode.INVALID_FIELD, "seq")
            accounts = obj["config"]["accounts"]
            account_ids = {account["account_id"] for account in accounts}
            customer_ids = {account["customer_id"] for account in accounts}
            if len(account_ids) != len(accounts) or len(customer_ids) != len(accounts):
                raise ContractError(ErrorCode.INVALID_FIELD, "config.accounts")

        ts = parse_timestamp(obj["ts"])
        received_at = parse_timestamp(obj["received_at"])
        assert ts is not None and received_at is not None
        if received_at < ts:
            raise ContractError(ErrorCode.INVALID_FIELD, "received_at")

        return Event(
            session_id=obj["session_id"],
            seq=obj["seq"],
            type=event_type,
            ts=ts,
            received_at=received_at,
            data=event_data(obj, event_type),
        )

    def check_fields(
        self, obj: Mapping[str, Any], fields: Mapping[str, FieldSpec], path: str
    ) -> ContractError | None:
        for name, spec in fields.items():
            sub = _join(path, name)
            if name not in obj:
                if spec.optional:
                    continue
                return ContractError(ErrorCode.MISSING_FIELD, sub)
            if problem := self.check_value(obj[name], spec, sub):
                return problem
        return None

    def check_value(self, value: Any, spec: FieldSpec, path: str) -> ContractError | None:
        if value is None:
            return None if spec.nullable else ContractError(ErrorCode.MISSING_FIELD, path)

        invalid = ContractError(ErrorCode.INVALID_FIELD, path)
        match spec.kind:
            case "str":
                if not isinstance(value, str):
                    return invalid
                if spec.min_length is not None and len(value) < spec.min_length:
                    return invalid
            case "int":
                if not is_json_int(value):
                    return invalid
                if spec.min_value is not None and value < spec.min_value:
                    return invalid
                if spec.max_value is not None and value > spec.max_value:
                    return invalid
            case "bool":
                if not isinstance(value, bool):
                    return invalid
            case "enum":
                assert spec.choices is not None
                if not isinstance(value, str) or value not in spec.choices:
                    return invalid
            case "timestamp":
                if not isinstance(value, str) or parse_timestamp(value) is None:
                    return invalid
            case "date":
                if not isinstance(value, str) or parse_date(value) is None:
                    return invalid
            case "object":
                assert spec.fields is not None
                if not isinstance(value, dict):
                    return invalid
                return self.check_fields(value, spec.fields, path)
            case "list":
                assert spec.item is not None
                if not isinstance(value, list):
                    return invalid
                for index, item in enumerate(value):
                    if problem := self.check_value(item, spec.item, f"{path}[{index}]"):
                        return problem
        return None

    def account_error(self, event: Event, accounts: Mapping[str, AccountState]) -> ContractError | None:
        if event.type not in MONEY_TYPES:
            return None
        account_id = event.data["account_id"]
        account = accounts.get(account_id)
        if account is None:
            return ContractError(ErrorCode.UNKNOWN_ACCOUNT, "account_id")
        if account.customer_id != event.customer_id:
            return ContractError(ErrorCode.INVALID_FIELD, "customer.id")
        if event.type is EventType.TRANSFER and event.data["rail"] == Rail.INTERNAL:
            destination = event.data["counterparty"]["account_id"]
            if destination not in accounts:
                return ContractError(ErrorCode.UNKNOWN_ACCOUNT, "counterparty.account_id")
            if destination == account_id:
                return ContractError(ErrorCode.INVALID_FIELD, "counterparty.account_id")
        return None
