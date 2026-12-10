from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal

from app.schemas.enums import OUTGOING_PAYMENT_TYPES, EventType

ValueType = Literal["int", "str", "bool"]

EVENT_FIELDS: Final[dict[str, tuple[ValueType, str]]] = {
    "event.type": ("str", "The event type, one of the event types."),
    "event.amount": ("int", "The amount in whole Taka (money events)."),
    "event.account_id": ("str", "The customer's own account at the bank (money events)."),
    "event.customer.id": ("str", "The customer."),
    "event.customer.segment": ("str", "STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL."),
    "event.customer.age_band": ("str", "18-25, 26-35, 36-45, 46-59 or 60+."),
    "event.customer.account_age_days": ("int", "Days since the customer's account was opened."),
    "event.customer.last_active_days": ("int", "Days since the customer was last active before tonight."),
    "event.customer.avg_monthly_out": ("int", "The customer's average monthly outgoing amount in Taka."),
    "event.customer.home_geo": ("str", "The customer's usual city or district."),
    "event.geo": ("str", "Where this event was made (transfer, MFS cash-out, login)."),
    "event.device_id": ("str", "The device used (transfer, login, password reset)."),
    "event.rail": ("str", "The transfer rail: NPSB, BEFTN, RTGS or INTERNAL."),
    "event.memo": ("str", "Free text the customer wrote on a transfer or MFS cash-out; may be absent or null."),
    "event.counterparty.account_id": ("str", "The payee's account (transfer)."),
    "event.counterparty.bank": ("str", "The payee's bank (transfer)."),
    "event.counterparty.name": ("str", "The payee's name (transfer)."),
    "event.counterparty.first_seen": ("str", "The date this customer first paid this payee, or null if never (transfer)."),
    "event.agent_id": ("str", "The MFS agent who paid the cash out."),
    "event.card_id": ("str", "The card used (card payment)."),
    "event.merchant.id": ("str", "The merchant (card payment)."),
    "event.merchant.category": ("str", "What the merchant sells, e.g. GROCERY (card payment)."),
    "event.merchant.country": ("str", "The merchant's country, e.g. BD (card payment)."),
    "event.entry_mode": ("str", "How the card was used: ONLINE or POS."),
    "event.biller_category": ("str", "What kind of bill, e.g. ELECTRICITY (bill payment)."),
    "event.source": ("str", "Who paid the salary (salary credit)."),
    "event.source_country": ("str", "Where the remittance came from (incoming remittance)."),
    "event.success": ("bool", "Whether the login worked (login)."),
    "event.old_device_id": ("str", "The device before the change (device change)."),
    "event.new_device_id": ("str", "The device after the change (device change)."),
    "event.method": ("str", "How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset)."),
    "event.beneficiary.account_id": ("str", "The account saved as a payee (beneficiary add)."),
    "event.beneficiary.bank": ("str", "The saved payee's bank (beneficiary add)."),
    "event.beneficiary.name": ("str", "The saved payee's name (beneficiary add)."),
    "event.ref_seq": ("int", "The seq of the earlier event the verdict is about (analyst verdict)."),
    "event.verdict": ("str", "FRAUD or LEGIT (analyst verdict)."),
}


@dataclass(frozen=True, slots=True)
class BuiltinFact:
    name: str
    type: ValueType
    applies_to: frozenset[EventType]
    meaning: str


_TRANSFER: Final = frozenset({EventType.TRANSFER})
_OUT_WITH_GEO: Final = frozenset({EventType.TRANSFER, EventType.MFS_CASHOUT})

BUILTIN_FACTS: Final[dict[str, BuiltinFact]] = {
    fact.name: fact
    for fact in (
        BuiltinFact(
            "account.balance",
            "int",
            OUTGOING_PAYMENT_TYPES,
            "What the customer could still spend from account_id just before this event.",
        ),
        BuiltinFact(
            "txn.hour",
            "int",
            OUTGOING_PAYMENT_TYPES,
            "The hour a clock in Dhaka showed when the event happened, 0-23.",
        ),
        BuiltinFact(
            "txn.geo_is_home",
            "bool",
            _OUT_WITH_GEO,
            "Whether geo is exactly customer.home_geo. Missing on events without a geo.",
        ),
        BuiltinFact(
            "txn.amount_pct_of_monthly_avg",
            "int",
            OUTGOING_PAYMENT_TYPES,
            "floor(amount * 100 / max(1, avg_monthly_out)).",
        ),
        BuiltinFact(
            "counterparty.is_new",
            "bool",
            _TRANSFER,
            "Whether this is a transfer to a payee this customer has never paid before: first_seen is null.",
        ),
        BuiltinFact(
            "counterparty.first_seen_days",
            "int",
            _TRANSFER,
            "How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. "
            "Missing if first_seen is null.",
        ),
        BuiltinFact(
            "counterparty.confirmed_fraud",
            "bool",
            _TRANSFER,
            "Whether the bank's analysts have confirmed this payee as a fraudster "
            "(a FRAUD verdict on an earlier transfer to it).",
        ),
        BuiltinFact(
            "counterparty.mins_since_beneficiary_add",
            "int",
            _TRANSFER,
            "Full minutes since this customer last added this payee as a beneficiary "
            "(beneficiary.account_id equal to counterparty.account_id). Missing if never.",
        ),
    )
}

FeatureKind = Literal["count", "distinct", "sum", "max", "latest", "mins_since"]
FilterOp = Literal["is_false", "is_true", "gte", "lte", "is_missing"]
Filter = tuple[str, FilterOp, Any]


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    name: str
    kind: FeatureKind
    types: frozenset[EventType]
    key: str
    window_min: int | None
    include_current: bool
    value_type: ValueType
    filter: Filter | None = None
    value_path: str | None = None

    @property
    def missing_when_empty(self) -> bool:
        return self.kind in ("max", "latest", "mins_since")


def _types(*names: EventType) -> frozenset[EventType]:
    return frozenset(names)


_LOGIN = _types(EventType.LOGIN)
_CARD = _types(EventType.CARD_TXN)
_CASH = _types(EventType.MFS_CASHOUT)
_TRANSFERS = _types(EventType.TRANSFER)
_OUT = OUTGOING_PAYMENT_TYPES
_FAILED: Filter = ("success", "is_false", None)
_SUCCEEDED: Filter = ("success", "is_true", None)

FEATURE_WINDOWS: Final[dict[str, tuple[int, ...]]] = {
    "f.failed_logins_{N}m": (20, 30, 45, 60),
    "f.out_count_{N}m": (10, 15, 20, 25, 30),
    "f.out_sum_{N}m": (15, 30, 60, 90),
}


def _build_features() -> dict[str, FeatureSpec]:
    specs: list[FeatureSpec] = [
        FeatureSpec("f.agents_90m", "distinct", _CASH, "account_id", 90, True, "int", value_path="agent_id"),
        FeatureSpec("f.bills_20m", "count", _types(EventType.BILL_PAY), "account_id", 20, False, "int"),
        FeatureSpec("f.card_30m", "count", _CARD, "card_id", 30, False, "int"),
        FeatureSpec("f.card_cnt_5m", "count", _CARD, "card_id", 5, False, "int"),
        FeatureSpec("f.card_count_10m", "count", _CARD, "card_id", 10, False, "int"),
        FeatureSpec("f.card_max_120m", "max", _CARD, "card_id", 120, True, "int"),
        FeatureSpec("f.card_max_30m", "max", _CARD, "card_id", 30, False, "int"),
        FeatureSpec("f.card_txn_15m", "count", _CARD, "card_id", 15, False, "int"),
        FeatureSpec("f.cash_count_60m", "count", _CASH, "customer.id", 60, False, "int"),
        FeatureSpec("f.cash_max_45m", "max", _CASH, "account_id", 45, False, "int"),
        FeatureSpec("f.cashouts_10m", "count", _CASH, "account_id", 10, False, "int"),
        FeatureSpec(
            "f.cp_senders_30m",
            "distinct",
            _TRANSFERS,
            "counterparty.account_id",
            30,
            True,
            "int",
            value_path="account_id",
        ),
        FeatureSpec(
            "f.cust_amt_60m",
            "sum",
            _types(EventType.TRANSFER, EventType.LOGIN),
            "customer.id",
            60,
            False,
            "int",
        ),
        FeatureSpec(
            "f.dev_big_60m",
            "count",
            _types(EventType.TRANSFER, EventType.MFS_CASHOUT),
            "device_id",
            60,
            False,
            "int",
            filter=("amount", "gte", 10000),
        ),
        FeatureSpec("f.dev_fail_30m", "count", _LOGIN, "device_id", 30, False, "int", filter=_FAILED),
        FeatureSpec(
            "f.dev_people_60m",
            "distinct",
            _types(EventType.LOGIN, EventType.TRANSFER),
            "device_id",
            60,
            False,
            "int",
            value_path="customer.id",
        ),
        FeatureSpec("f.devices_60m", "distinct", _LOGIN, "customer.id", 60, False, "int", value_path="device_id"),
        FeatureSpec("f.failed_25m", "count", _LOGIN, "customer.id", 25, False, "int", filter=_FAILED),
        FeatureSpec("f.last_memo", "latest", _TRANSFERS, "account_id", None, False, "str", value_path="memo"),
        FeatureSpec(
            "f.last_out_memo",
            "latest",
            _types(EventType.TRANSFER, EventType.MFS_CASHOUT),
            "account_id",
            None,
            False,
            "str",
            value_path="memo",
        ),
        FeatureSpec(
            "f.last_reset_method",
            "latest",
            _types(EventType.PASSWORD_RESET),
            "customer.id",
            None,
            False,
            "str",
            value_path="method",
        ),
        FeatureSpec(
            "f.mins_since_device_change",
            "mins_since",
            _types(EventType.DEVICE_CHANGE),
            "customer.id",
            None,
            False,
            "int",
        ),
        FeatureSpec("f.mins_since_fail", "mins_since", _LOGIN, "customer.id", None, False, "int", filter=_FAILED),
        FeatureSpec("f.mins_since_login", "mins_since", _LOGIN, "customer.id", None, False, "int", filter=_SUCCEEDED),
        FeatureSpec("f.mins_since_out", "mins_since", _OUT, "account_id", None, False, "int"),
        FeatureSpec(
            "f.mins_since_reset",
            "mins_since",
            _types(EventType.PASSWORD_RESET),
            "customer.id",
            None,
            False,
            "int",
        ),
        FeatureSpec(
            "f.mins_since_sim_swap",
            "mins_since",
            _types(EventType.SIM_SWAP),
            "customer.id",
            None,
            False,
            "int",
        ),
        FeatureSpec(
            "f.new_device",
            "latest",
            _types(EventType.DEVICE_CHANGE),
            "customer.id",
            None,
            False,
            "str",
            value_path="new_device_id",
        ),
        FeatureSpec("f.out_cnt_60m", "count", _OUT, "account_id", 60, False, "int"),
        FeatureSpec(
            "f.out_new_sum_90m",
            "sum",
            _TRANSFERS,
            "account_id",
            90,
            False,
            "int",
            filter=("counterparty.first_seen", "is_missing", None),
        ),
        FeatureSpec("f.out_sum_30m_inc", "sum", _OUT, "account_id", 30, True, "int"),
        FeatureSpec(
            "f.payers_60m",
            "distinct",
            _TRANSFERS,
            "counterparty.account_id",
            60,
            False,
            "int",
            value_path="account_id",
        ),
        FeatureSpec(
            "f.senders_15m",
            "distinct",
            _TRANSFERS,
            "counterparty.account_id",
            15,
            True,
            "int",
            value_path="account_id",
        ),
        FeatureSpec(
            "f.senders_to_cp_60m",
            "distinct",
            _TRANSFERS,
            "counterparty.account_id",
            60,
            True,
            "int",
            value_path="account_id",
        ),
        FeatureSpec("f.small_card_10m", "count", _CARD, "card_id", 10, False, "int", filter=("amount", "lte", 100)),
        FeatureSpec("f.tr_max_60m", "max", _TRANSFERS, "account_id", 60, False, "int"),
    ]
    for n in FEATURE_WINDOWS["f.failed_logins_{N}m"]:
        specs.append(
            FeatureSpec(f"f.failed_logins_{n}m", "count", _LOGIN, "customer.id", n, False, "int", filter=_FAILED)
        )
    for n in FEATURE_WINDOWS["f.out_count_{N}m"]:
        specs.append(FeatureSpec(f"f.out_count_{n}m", "count", _OUT, "account_id", n, False, "int"))
    for n in FEATURE_WINDOWS["f.out_sum_{N}m"]:
        specs.append(FeatureSpec(f"f.out_sum_{n}m", "sum", _OUT, "account_id", n, False, "int"))

    by_name = {spec.name: spec for spec in specs}
    assert len(by_name) == len(specs)
    for spec in specs:
        assert spec.kind not in ("distinct", "latest") or spec.value_path, spec.name
        assert spec.kind not in ("latest", "mins_since") or spec.window_min is None, spec.name
    return dict(sorted(by_name.items()))


FEATURES: Final[dict[str, FeatureSpec]] = _build_features()

ALL_KEYWORDS: Final[frozenset[str]] = frozenset(EVENT_FIELDS) | frozenset(BUILTIN_FACTS) | frozenset(FEATURES)

KEY_NAMES: Final[dict[str, str]] = {
    "account_id": "account (account_id)",
    "customer.id": "customer (customer.id)",
    "card_id": "card (card_id)",
    "device_id": "device (device_id)",
    "counterparty.account_id": "payee account (counterparty.account_id)",
}

TYPE_PLURALS: Final[dict[EventType, str]] = {
    EventType.LOGIN: "logins",
    EventType.DEVICE_CHANGE: "device changes",
    EventType.SIM_SWAP: "SIM swaps",
    EventType.PASSWORD_RESET: "password resets",
    EventType.TRANSFER: "transfers",
    EventType.MFS_CASHOUT: "MFS cash-outs",
    EventType.CARD_TXN: "card payments",
    EventType.BILL_PAY: "bill payments",
}

_TYPE_ORDER: Final = (
    EventType.TRANSFER,
    EventType.MFS_CASHOUT,
    EventType.CARD_TXN,
    EventType.BILL_PAY,
    EventType.LOGIN,
    EventType.DEVICE_CHANGE,
    EventType.SIM_SWAP,
    EventType.PASSWORD_RESET,
)


def _types_phrase(types: frozenset[EventType]) -> str:
    ordered = [t for t in _TYPE_ORDER if t in types]
    words = [TYPE_PLURALS[t] for t in ordered]
    spoken = words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]
    return f"{spoken} ({', '.join(t.value for t in ordered)})"


def _filter_phrase(spec: FeatureSpec) -> str:
    if spec.filter is None:
        return ""
    path, op, value = spec.filter
    match op:
        case "is_false":
            return f" whose event.{path} equals false"
        case "is_true":
            return f" whose event.{path} equals true"
        case "gte":
            return f" whose event.{path} is at least {value}"
        case "lte":
            return f" whose event.{path} is at most {value}"
        case "is_missing":
            return f" whose event.{path} is missing or null"
    raise ValueError(op)


def describe_feature(spec: FeatureSpec) -> str:
    among = f"the earlier {_types_phrase(spec.types)} of the same {KEY_NAMES[spec.key]}{_filter_phrase(spec)}"
    window = (
        f", whose time is in the {spec.window_min} minutes before this event (both ends of the window included)"
        if spec.window_min is not None
        else ""
    )
    current = (
        " The current event also counts if it qualifies."
        if spec.include_current
        else " The current event does not count."
    )
    match spec.kind:
        case "count":
            return f"Number of {among}{window}.{current} 0 if none."
        case "distinct":
            return (
                f"Number of different values of event.{spec.value_path} (values of different types differ) "
                f"among {among}{window}.{current} 0 if none."
            )
        case "sum":
            return (
                f"Sum of event.amount over {among}{window}; events without event.amount are skipped.{current} "
                "0 if none."
            )
        case "max":
            return f"Largest event.amount among {among}{window}.{current} Missing if none."
        case "latest":
            return (
                f"The event.{spec.value_path} of the latest earlier event among {among.removeprefix('the earlier ')}. "
                f"Missing if there is none, or if that event has no event.{spec.value_path}."
            )
        case "mins_since":
            return (
                f"Whole minutes, rounded down, from the latest earlier event among "
                f"{among.removeprefix('the earlier ')} to this event. Missing if there is none."
            )
    raise ValueError(spec.kind)


def keyword_type(name: str) -> ValueType | None:
    if name in EVENT_FIELDS:
        return EVENT_FIELDS[name][0]
    if name in BUILTIN_FACTS:
        return BUILTIN_FACTS[name].type
    if name in FEATURES:
        return FEATURES[name].value_type
    return None


def is_echoed_fact(name: str) -> bool:
    return name in BUILTIN_FACTS or name in FEATURES


EVENT_PLAIN_NAMES: Final[dict[EventType, str]] = {
    EventType.LOGIN: "login",
    EventType.DEVICE_CHANGE: "device change",
    EventType.SIM_SWAP: "SIM swap",
    EventType.PASSWORD_RESET: "password reset",
    EventType.BENEFICIARY_ADD: "beneficiary add",
    EventType.TRANSFER: "transfer",
    EventType.MFS_CASHOUT: "MFS cash-out",
    EventType.CARD_TXN: "card payment",
    EventType.BILL_PAY: "bill payment",
    EventType.SALARY_CREDIT: "salary credit",
    EventType.REMITTANCE_IN: "incoming remittance",
    EventType.ANALYST_VERDICT: "analyst verdict",
}

OUTCOME_WORDS: Final[dict[str, str]] = {
    "APPROVE": "approve",
    "HOLD": "hold",
    "DECLINE": "decline",
    "ACCOUNT_TAKEOVER": "account takeover",
    "MULE_ACTIVITY": "mule activity",
    "SOCIAL_ENGINEERING_SCAM": "social engineering scam",
    "CARD_TESTING": "card testing",
    "DORMANT_REACTIVATION": "dormant reactivation",
    "NONE": "no fraud reason",
    "freeze": "freeze the account",
    "stop": "don't check any further rules",
    "continue": "keep checking the rest",
}

BOUNDARY_PHRASES: Final[dict[str, tuple[str, ...]]] = {
    "gte": ("X or more", "at least X"),
    "lte": ("X or less", "no more than X"),
    "gt": ("more than X",),
    "lt": ("less than X",),
}
