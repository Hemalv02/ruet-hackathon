from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final, Literal, NotRequired, TypedDict

from app.schemas.enums import (
    MONEY_IN_TYPES,
    MONEY_OUT_TYPES,
    MONEY_TYPES,
    RULE_DECISIONS,
    RULE_REASONS,
    AgeBand,
    EntryMode,
    EventType,
    Rail,
    Segment,
    Verdict,
)

Kind = Literal["str", "int", "bool", "enum", "timestamp", "date", "object", "list"]


@dataclass(frozen=True, slots=True)
class FieldSpec:
    kind: Kind
    optional: bool = False
    nullable: bool = False
    choices: frozenset[str] | None = None
    fields: Mapping[str, FieldSpec] | None = None
    item: FieldSpec | None = None
    min_value: int | None = None
    max_value: int | None = None
    min_length: int | None = None


def _str(*, min_length: int | None = None) -> FieldSpec:
    return FieldSpec("str", min_length=min_length)


def _int(min_value: int | None = None, max_value: int | None = None) -> FieldSpec:
    return FieldSpec("int", min_value=min_value, max_value=max_value)


def _enum(values: Any) -> FieldSpec:
    return FieldSpec("enum", choices=frozenset(str(v) for v in values))


def _obj(**fields: FieldSpec) -> FieldSpec:
    return FieldSpec("object", fields=fields)


def _list(item: FieldSpec) -> FieldSpec:
    return FieldSpec("list", item=item)


STR: Final = _str()
BOOL: Final = FieldSpec("bool")
TIMESTAMP: Final = FieldSpec("timestamp")
AMOUNT: Final = _int(min_value=1)
MEMO: Final = FieldSpec("str", optional=True, nullable=True)

CUSTOMER: Final = _obj(
    id=STR,
    segment=_enum(Segment),
    age_band=_enum(AgeBand),
    account_age_days=_int(0),
    last_active_days=_int(0),
    avg_monthly_out=_int(0),
    home_geo=STR,
)
COUNTERPARTY: Final = _obj(
    account_id=STR,
    bank=STR,
    name=STR,
    first_seen=FieldSpec("date", nullable=True),
)
BENEFICIARY: Final = _obj(account_id=STR, bank=STR, name=STR)
MERCHANT: Final = _obj(id=STR, category=STR, country=STR)

RULE_TEXT: Final = _obj(id=STR, priority=_int(), enabled=BOOL, text=STR)
RULESET: Final = _obj(
    version=STR,
    default=_obj(decision=_enum(RULE_DECISIONS), reason=_enum(RULE_REASONS)),
    rules=_list(RULE_TEXT),
)

ACCOUNT_CONFIG: Final = _obj(account_id=STR, customer_id=STR, balance=_int(0))
SESSION_CONFIG: Final = _obj(
    night_start=TIMESTAMP,
    night_end=TIMESTAMP,
    hold_capacity_per_hour=_int(0),
    gap_timeout_ms=_int(0, 8000),
    accounts=_list(ACCOUNT_CONFIG),
    rules=RULESET,
)

ENVELOPE: Final[dict[str, FieldSpec]] = {
    "session_id": _str(min_length=1),
    "seq": _int(1, 2**63 - 1),
    "ts": TIMESTAMP,
    "received_at": TIMESTAMP,
}

EVENT_SPECS: Final[dict[EventType, dict[str, FieldSpec]]] = {
    EventType.ANALYST_VERDICT: {"ref_seq": _int(min_value=1), "verdict": _enum(Verdict)},
    EventType.BENEFICIARY_ADD: {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    EventType.BILL_PAY: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "biller_category": STR,
    },
    EventType.CARD_TXN: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "card_id": STR,
        "merchant": MERCHANT,
        "entry_mode": _enum(EntryMode),
    },
    EventType.DEVICE_CHANGE: {"customer": CUSTOMER, "old_device_id": STR, "new_device_id": STR},
    EventType.LOGIN: {"customer": CUSTOMER, "device_id": STR, "geo": STR, "success": BOOL},
    EventType.MFS_CASHOUT: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "agent_id": STR,
        "geo": STR,
        "memo": MEMO,
    },
    EventType.PASSWORD_RESET: {"customer": CUSTOMER, "device_id": STR, "method": STR},
    EventType.REMITTANCE_IN: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "source_country": STR,
    },
    EventType.RULES_UPDATE: {"rules": RULESET},
    EventType.SALARY_CREDIT: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "source": STR,
    },
    EventType.SESSION_END: {},
    EventType.SESSION_START: {"config": SESSION_CONFIG},
    EventType.SIM_SWAP: {"customer": CUSTOMER},
    EventType.TRANSFER: {
        "customer": CUSTOMER,
        "account_id": STR,
        "amount": AMOUNT,
        "rail": _enum(Rail),
        "device_id": STR,
        "geo": STR,
        "counterparty": COUNTERPARTY,
        "memo": MEMO,
    },
}

assert set(EVENT_SPECS) == set(EventType)


class CustomerBlock(TypedDict):
    id: str
    segment: str
    age_band: str
    account_age_days: int
    last_active_days: int
    avg_monthly_out: int
    home_geo: str


class CounterpartyBlock(TypedDict):
    account_id: str
    bank: str
    name: str
    first_seen: str | None


class BeneficiaryBlock(TypedDict):
    account_id: str
    bank: str
    name: str


class MerchantBlock(TypedDict):
    id: str
    category: str
    country: str


class RuleTextJSON(TypedDict):
    id: str
    priority: int
    enabled: bool
    text: str


class RulesetDefaultJSON(TypedDict):
    decision: str
    reason: str


class RulesetJSON(TypedDict):
    version: str
    default: RulesetDefaultJSON
    rules: list[RuleTextJSON]


class AccountConfigJSON(TypedDict):
    account_id: str
    customer_id: str
    balance: int


class SessionConfigJSON(TypedDict):
    night_start: str
    night_end: str
    hold_capacity_per_hour: int
    gap_timeout_ms: int
    accounts: list[AccountConfigJSON]
    rules: RulesetJSON


class EnvelopeJSON(TypedDict):
    session_id: str
    seq: int
    type: str
    ts: str
    received_at: str


class SessionStartJSON(EnvelopeJSON):
    config: SessionConfigJSON


class SessionEndJSON(EnvelopeJSON):
    pass


class RulesUpdateJSON(EnvelopeJSON):
    rules: RulesetJSON


class AnalystVerdictJSON(EnvelopeJSON):
    ref_seq: int
    verdict: str


class BeneficiaryAddJSON(EnvelopeJSON):
    customer: CustomerBlock
    beneficiary: BeneficiaryBlock


class DeviceChangeJSON(EnvelopeJSON):
    customer: CustomerBlock
    old_device_id: str
    new_device_id: str


class LoginJSON(EnvelopeJSON):
    customer: CustomerBlock
    device_id: str
    geo: str
    success: bool


class PasswordResetJSON(EnvelopeJSON):
    customer: CustomerBlock
    device_id: str
    method: str


class SimSwapJSON(EnvelopeJSON):
    customer: CustomerBlock


class MoneyEventJSON(EnvelopeJSON):
    customer: CustomerBlock
    account_id: str
    amount: int


class TransferJSON(MoneyEventJSON):
    rail: str
    device_id: str
    geo: str
    counterparty: CounterpartyBlock
    memo: NotRequired[str | None]


class MfsCashoutJSON(MoneyEventJSON):
    agent_id: str
    geo: str
    memo: NotRequired[str | None]


class CardTxnJSON(MoneyEventJSON):
    card_id: str
    merchant: MerchantBlock
    entry_mode: str


class BillPayJSON(MoneyEventJSON):
    biller_category: str


class SalaryCreditJSON(MoneyEventJSON):
    source: str


class RemittanceInJSON(MoneyEventJSON):
    source_country: str


EventJSON = (
    SessionStartJSON
    | SessionEndJSON
    | RulesUpdateJSON
    | AnalystVerdictJSON
    | BeneficiaryAddJSON
    | DeviceChangeJSON
    | LoginJSON
    | PasswordResetJSON
    | SimSwapJSON
    | TransferJSON
    | MfsCashoutJSON
    | CardTxnJSON
    | BillPayJSON
    | SalaryCreditJSON
    | RemittanceInJSON
)

_TS_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00")
_DATE_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_timestamp(value: str) -> datetime | None:
    if not _TS_RE.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_date(value: str) -> date | None:
    if not _DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def is_json_int(value: Any) -> bool:
    return type(value) is int


class _Missing:
    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING: Final = _Missing()


def get_path(obj: Mapping[str, Any], path: str) -> Any:
    current: Any = obj
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return MISSING
        current = current[part]
    return MISSING if current is None else current


def _declared_fields(obj: Mapping[str, Any], fields: Mapping[str, FieldSpec]) -> dict[str, Any]:
    return {name: _declared_value(obj[name], spec) for name, spec in fields.items() if name in obj}


def _declared_value(value: Any, spec: FieldSpec) -> Any:
    if spec.fields is not None:
        return _declared_fields(value, spec.fields)
    if spec.item is not None:
        return [_declared_value(item, spec.item) for item in value]
    return value


def event_data(obj: Mapping[str, Any], event_type: EventType) -> dict[str, Any]:
    data = _declared_fields(obj, ENVELOPE | EVENT_SPECS[event_type])
    data["type"] = obj["type"]

    if event_type is EventType.LOGIN and is_json_int(amount := obj.get("amount")):
        data["amount"] = amount
    if event_type is EventType.MFS_CASHOUT and isinstance(device_id := obj.get("device_id"), str):
        data["device_id"] = device_id
    return data


def canonical_payload(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class Event:
    session_id: str
    seq: int
    type: EventType
    ts: datetime
    received_at: datetime
    data: dict[str, Any] = field(repr=False)

    @property
    def ts_epoch(self) -> int:
        return int(self.ts.timestamp())

    @property
    def is_money(self) -> bool:
        return self.type in MONEY_TYPES

    @property
    def is_money_in(self) -> bool:
        return self.type in MONEY_IN_TYPES

    @property
    def is_money_out(self) -> bool:
        return self.type in MONEY_OUT_TYPES

    @property
    def account_id(self) -> str | None:
        return self.data.get("account_id") if self.is_money else None

    @property
    def amount(self) -> int | None:
        return self.data.get("amount") if self.is_money else None

    @property
    def customer_id(self) -> str | None:
        customer = self.data.get("customer")
        return customer["id"] if isinstance(customer, dict) else None

    def get(self, path: str) -> Any:
        return get_path(self.data, path)

    def direct_value(self, path: str) -> Any:
        if path == "type" or path.split(".", 1)[0] in EVENT_SPECS[self.type]:
            return self.get(path)
        return MISSING

    def payload_key(self) -> str:
        return hashlib.sha256(canonical_payload(self.data).encode("utf-8")).hexdigest()
