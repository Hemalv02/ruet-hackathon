import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.repositories.sessions import InMemorySessionRepository
from app.schemas.enums import ErrorCode, EventType
from app.schemas.errors import ContractError
from app.schemas.events import MISSING
from app.schemas.keywords import ALL_KEYWORDS, BUILTIN_FACTS, EVENT_FIELDS, FEATURES, is_echoed_fact
from app.schemas.responses import ACK_BODY, DecideResponse
from app.schemas.rules import (
    CompiledRuleset,
    Ruleset,
    RuleShapeError,
    compiled_rule_to_json,
    parse_compiled_rule,
)
from app.services.decide import DecideService
from app.services.validation import EventValidator

NIGHT_0 = json.loads((Path(__file__).parent / "fixtures" / "night_0.json").read_text())
EVENTS = {d["event"]["seq"]: d["event"] for d in NIGHT_0["deliveries"]}
EXPECTED = {d["event"]["seq"]: (d["status"], d["body"]) for d in NIGHT_0["deliveries"]}
TRANSFER = EVENTS[6]

R2_COMPILED = [
    {
        "id": "R-ATO-02",
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True,
    },
    {
        "id": "R-ATO-03",
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
        "stop": False,
    },
]

validator = EventValidator()


def encode(obj: Any) -> bytes:
    return json.dumps(obj).encode()


def error_of(obj: Any) -> ErrorCode:
    with pytest.raises(ContractError) as caught:
        validator.parse(obj if isinstance(obj, bytes) else encode(obj))
    return caught.value.code


def mutated(base: dict[str, Any], path: str, value: Any = ..., delete: bool = False) -> dict[str, Any]:
    obj = copy.deepcopy(base)
    *parents, last = path.split(".")
    target = obj
    for part in parents:
        target = target[part]
    if delete:
        del target[last]
    else:
        target[last] = value
    return obj


@pytest.mark.parametrize("seq", sorted(EVENTS))
def test_night0_events_are_valid(seq: int) -> None:
    event = validator.parse(encode(EVENTS[seq]))
    assert event.seq == seq
    assert event.type == EventType(EVENTS[seq]["type"])


@pytest.mark.parametrize("seq", sorted(EXPECTED))
def test_night0_bodies_match_response_schema(seq: int) -> None:
    status, body = EXPECTED[seq]
    assert status == 200
    assert DecideResponse.model_validate(body).body() == body


def test_ack_body_is_exact() -> None:
    assert ACK_BODY == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def test_event_paths_and_missing() -> None:
    event = validator.parse(encode(TRANSFER))
    assert event.get("counterparty.account_id") == "X-771"
    assert event.get("counterparty.first_seen") is MISSING
    assert event.get("merchant.category") is MISSING
    assert event.account_id == "A-113" and event.amount == 15000 and event.customer_id == "C-113"
    assert event.is_money_out and not event.is_money_in


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"{not json", ErrorCode.MALFORMED_JSON),
        (b"[1, 2]", ErrorCode.MALFORMED_JSON),
        (b'"text"', ErrorCode.MALFORMED_JSON),
        (b'{"amount": NaN}', ErrorCode.MALFORMED_JSON),
        (b"\xff\xfe", ErrorCode.MALFORMED_JSON),
    ],
)
def test_malformed_json(raw: bytes, code: ErrorCode) -> None:
    assert error_of(raw) == code


@pytest.mark.parametrize(
    ("path", "value", "delete", "code"),
    [
        ("session_id", None, True, ErrorCode.MISSING_FIELD),
        ("seq", None, False, ErrorCode.MISSING_FIELD),
        ("seq", "6", False, ErrorCode.INVALID_FIELD),
        ("seq", 0, False, ErrorCode.INVALID_FIELD),
        ("seq", True, False, ErrorCode.INVALID_FIELD),
        ("type", None, True, ErrorCode.MISSING_FIELD),
        ("type", "WIRE", False, ErrorCode.UNKNOWN_TYPE),
        ("type", "transfer", False, ErrorCode.UNKNOWN_TYPE),
        ("ts", "2026-12-10 23:20:00", False, ErrorCode.INVALID_FIELD),
        ("ts", "2026-12-10T23:20:00Z", False, ErrorCode.INVALID_FIELD),
        ("ts", "2026-02-30T23:20:00+06:00", False, ErrorCode.INVALID_FIELD),
        ("received_at", "2026-12-10T23:19:59+06:00", False, ErrorCode.INVALID_FIELD),
        ("amount", None, True, ErrorCode.MISSING_FIELD),
        ("amount", 0, False, ErrorCode.INVALID_FIELD),
        ("amount", -5, False, ErrorCode.INVALID_FIELD),
        ("amount", 150.5, False, ErrorCode.INVALID_FIELD),
        ("amount", 15000.0, False, ErrorCode.INVALID_FIELD),
        ("amount", "15000", False, ErrorCode.INVALID_FIELD),
        ("amount", True, False, ErrorCode.INVALID_FIELD),
        ("rail", "SWIFT", False, ErrorCode.INVALID_FIELD),
        ("account_id", 113, False, ErrorCode.INVALID_FIELD),
        ("customer", None, False, ErrorCode.MISSING_FIELD),
        ("customer", "C-113", False, ErrorCode.INVALID_FIELD),
        ("customer.segment", "VIP", False, ErrorCode.INVALID_FIELD),
        ("customer.age_band", "60", False, ErrorCode.INVALID_FIELD),
        ("customer.home_geo", None, True, ErrorCode.MISSING_FIELD),
        ("customer.avg_monthly_out", -1, False, ErrorCode.INVALID_FIELD),
        ("counterparty.first_seen", None, True, ErrorCode.MISSING_FIELD),
        ("counterparty.first_seen", "2026/01/01", False, ErrorCode.INVALID_FIELD),
        ("counterparty.bank", None, False, ErrorCode.MISSING_FIELD),
        ("memo", 5, False, ErrorCode.INVALID_FIELD),
    ],
)
def test_transfer_field_errors(path: str, value: Any, delete: bool, code: ErrorCode) -> None:
    assert error_of(mutated(TRANSFER, path, value, delete)) == code


@pytest.mark.parametrize(
    ("path", "value", "delete"),
    [
        ("memo", None, True),
        ("memo", None, False),
        ("memo", "", False),
        ("counterparty.first_seen", "2026-01-15", False),
        ("extra_field", {"anything": 1}, False),
        ("customer.unlisted", "ignored", False),
        ("amount", 10**15, False),
    ],
)
def test_transfer_accepted_variants(path: str, value: Any, delete: bool) -> None:
    validator.parse(encode(mutated(TRANSFER, path, value, delete)))


def _event(type_: str, **fields: Any) -> dict[str, Any]:
    return {
        "session_id": "S-014",
        "seq": 9,
        "type": type_,
        "ts": "2026-12-10T23:25:00+06:00",
        "received_at": "2026-12-10T23:25:00+06:00",
        **fields,
    }


CUSTOMER = TRANSFER["customer"]
VALID_OF_EACH_TYPE = {
    "ANALYST_VERDICT": _event("ANALYST_VERDICT", ref_seq=6, verdict="FRAUD"),
    "BENEFICIARY_ADD": _event(
        "BENEFICIARY_ADD", customer=CUSTOMER, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}
    ),
    "BILL_PAY": _event("BILL_PAY", customer=CUSTOMER, account_id="A-113", amount=900, biller_category="ELECTRICITY"),
    "CARD_TXN": _event(
        "CARD_TXN",
        customer=CUSTOMER,
        account_id="A-113",
        amount=50,
        card_id="K-1",
        merchant={"id": "M-1", "category": "GROCERY", "country": "BD"},
        entry_mode="ONLINE",
    ),
    "DEVICE_CHANGE": _event("DEVICE_CHANGE", customer=CUSTOMER, old_device_id="D-1", new_device_id="D-2"),
    "LOGIN": _event("LOGIN", customer=CUSTOMER, device_id="D-1", geo="Dhaka", success=True),
    "MFS_CASHOUT": _event(
        "MFS_CASHOUT", customer=CUSTOMER, account_id="A-113", amount=2000, agent_id="AG-1", geo="Dhaka"
    ),
    "PASSWORD_RESET": _event("PASSWORD_RESET", customer=CUSTOMER, device_id="D-1", method="SMS_OTP"),
    "REMITTANCE_IN": _event(
        "REMITTANCE_IN", customer=CUSTOMER, account_id="A-113", amount=30000, source_country="MY"
    ),
    "RULES_UPDATE": _event("RULES_UPDATE", rules=EVENTS[5]["rules"]),
    "SALARY_CREDIT": _event("SALARY_CREDIT", customer=CUSTOMER, account_id="A-113", amount=40000, source="ACME"),
    "SESSION_END": _event("SESSION_END"),
    "SESSION_START": EVENTS[1],
    "SIM_SWAP": _event("SIM_SWAP", customer=CUSTOMER),
    "TRANSFER": TRANSFER,
}


def test_every_event_type_has_a_valid_sample() -> None:
    assert set(VALID_OF_EACH_TYPE) == {t.value for t in EventType}


@pytest.mark.parametrize("type_", sorted(VALID_OF_EACH_TYPE))
def test_every_event_type_validates(type_: str) -> None:
    assert validator.parse(encode(VALID_OF_EACH_TYPE[type_])).type == EventType(type_)


@pytest.mark.parametrize(
    ("type_", "path", "value", "delete", "code"),
    [
        ("ANALYST_VERDICT", "verdict", "MAYBE", False, ErrorCode.INVALID_FIELD),
        ("ANALYST_VERDICT", "ref_seq", None, True, ErrorCode.MISSING_FIELD),
        ("CARD_TXN", "entry_mode", "CHIP", False, ErrorCode.INVALID_FIELD),
        ("CARD_TXN", "merchant.country", None, True, ErrorCode.MISSING_FIELD),
        ("LOGIN", "success", "false", False, ErrorCode.INVALID_FIELD),
        ("LOGIN", "success", 0, False, ErrorCode.INVALID_FIELD),
        ("BENEFICIARY_ADD", "beneficiary.account_id", None, False, ErrorCode.MISSING_FIELD),
        ("SESSION_START", "config.gap_timeout_ms", "1500", False, ErrorCode.INVALID_FIELD),
        ("SESSION_START", "config.gap_timeout_ms", 0, False, ErrorCode.INVALID_FIELD),
        ("SESSION_START", "config.accounts", None, True, ErrorCode.MISSING_FIELD),
        ("SESSION_START", "config.rules", None, True, ErrorCode.MISSING_FIELD),
        ("RULES_UPDATE", "rules", None, False, ErrorCode.MISSING_FIELD),
        ("MFS_CASHOUT", "agent_id", None, True, ErrorCode.MISSING_FIELD),
        ("PASSWORD_RESET", "method", None, True, ErrorCode.MISSING_FIELD),
    ],
)
def test_type_specific_errors(type_: str, path: str, value: Any, delete: bool, code: ErrorCode) -> None:
    assert error_of(mutated(VALID_OF_EACH_TYPE[type_], path, value, delete)) == code


def test_error_statuses() -> None:
    assert ContractError(ErrorCode.MISSING_FIELD).status == 400
    assert ContractError(ErrorCode.PAYLOAD_MISMATCH).status == 409
    assert ContractError(ErrorCode.STALE_SEQ).status == 409
    assert ContractError(ErrorCode.COMPILATION_FAILED).status == 422
    assert not ContractError(ErrorCode.UNKNOWN_ACCOUNT).consumes_seq
    assert ContractError(ErrorCode.COMPILATION_FAILED).consumes_seq


def test_ruleset_order_and_enabled() -> None:
    ruleset = Ruleset.from_json(
        {
            "version": "T",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": "b", "priority": 5, "enabled": True, "text": ""},
                {"id": "a", "priority": 5, "enabled": True, "text": ""},
                {"id": "Z", "priority": 5, "enabled": True, "text": ""},
                {"id": "c", "priority": 1, "enabled": False, "text": ""},
                {"id": "d", "priority": -3, "enabled": True, "text": ""},
            ],
        }
    )
    assert [r.id for r in ruleset.evaluation_order()] == ["d", "Z", "a", "b"]


def test_r2_compiled_rules_roundtrip_and_facts() -> None:
    rules = tuple(parse_compiled_rule(r) for r in R2_COMPILED)
    for parsed, original in zip(rules, R2_COMPILED, strict=True):
        expected = copy.deepcopy(original)
        expected["then"].setdefault("freeze", False)
        assert compiled_rule_to_json(parsed) == expected
    compiled = CompiledRuleset("R-2", "APPROVE", "NONE", rules)
    echoed = [f for f in compiled.facts_read() if is_echoed_fact(f)]
    assert set(echoed) == set(EXPECTED[6][1]["facts"])
    assert "event.amount" in compiled.facts_read() and "event.amount" not in echoed


@pytest.mark.parametrize(
    "bad",
    [
        {"fact": "x", "op": "gte", "value": "5"},
        {"fact": "x", "op": "gte", "value": True},
        {"fact": "x", "op": "in", "value": "BD"},
        {"fact": "x", "op": "contains_any", "value": [1]},
        {"fact": "x", "op": "between", "value": 1},
        {"fact": "x", "op": "eq"},
        {"all": {"fact": "x", "op": "eq", "value": 1}},
        {"fact": "x", "op": "eq", "value": 1, "extra": 2},
    ],
)
def test_bad_conditions_rejected(bad: dict[str, Any]) -> None:
    rule = {"id": "R", "when": bad, "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False}
    with pytest.raises(RuleShapeError):
        parse_compiled_rule(rule)


def test_freeze_only_on_decline() -> None:
    rule = {
        "id": "R",
        "when": {"all": []},
        "then": {"decision": "HOLD", "reason": "NONE", "freeze": True},
        "stop": False,
    }
    with pytest.raises(RuleShapeError):
        parse_compiled_rule(rule)


def test_keyword_table_shape() -> None:
    assert len(EVENT_FIELDS) == 36
    assert len(BUILTIN_FACTS) == 8
    assert len(FEATURES) == 49
    assert {"f.failed_logins_20m", "f.failed_logins_60m", "f.out_count_25m", "f.out_sum_90m"} <= set(FEATURES)
    assert "f.failed_logins_15m" not in ALL_KEYWORDS
    assert "f.out_sum_10m" not in ALL_KEYWORDS
    assert set(EXPECTED[6][1]["facts"]) <= ALL_KEYWORDS
    assert FEATURES["f.cp_senders_30m"].include_current
    assert not FEATURES["f.payers_60m"].include_current
    assert FEATURES["f.card_max_30m"].missing_when_empty
    assert not FEATURES["f.bills_20m"].missing_when_empty


def _service() -> DecideService:
    from app.services.bank import BankService
    from app.services.facts import FactService
    from app.services.rule_engine import RuleEngine
    from tests.test_engine import TableCompiler, TEXTS

    return DecideService(
        InMemorySessionRepository(),
        EventValidator(),
        BankService(FactService(), RuleEngine()),
        compiler=TableCompiler(TEXTS),
        compile_wait_seconds=2.0,
    )


def _run(steps: Any) -> Any:
    async def go() -> Any:
        service = _service()

        async def call(obj: Any) -> tuple[int, dict[str, Any]]:
            return await service.handle(obj if isinstance(obj, bytes) else encode(obj))

        return await steps(call)

    return asyncio.run(go())


def test_service_night0_non_money_events_in_seq_order() -> None:
    async def steps(call: Any) -> None:
        for seq in (1, 2, 3, 4, 5, 7):
            assert await call(EVENTS[seq]) == EXPECTED[seq]

    _run(steps)


def test_service_duplicate_mismatch_and_unknowns() -> None:
    async def steps(call: Any) -> None:
        login = VALID_OF_EACH_TYPE["LOGIN"] | {"session_id": "S-X"}
        assert await call(login) == (400, {"error": "UNKNOWN_SESSION"})
        await call(EVENTS[1])
        assert await call(EVENTS[1]) == EXPECTED[1]
        changed_start = mutated(EVENTS[1], "config.hold_capacity_per_hour", 6)
        assert await call(changed_start) == (409, {"error": "PAYLOAD_MISMATCH"})
        assert await call(EVENTS[2]) == EXPECTED[2]
        assert await call(EVENTS[2]) == EXPECTED[2]
        assert await call(mutated(EVENTS[2], "geo", "Khulna")) == (409, {"error": "PAYLOAD_MISMATCH"})
        assert await call(mutated(TRANSFER, "account_id", "A-999")) == (400, {"error": "UNKNOWN_ACCOUNT"})
        internal = mutated(mutated(TRANSFER, "rail", "INTERNAL"), "counterparty.account_id", "A-404")
        assert await call(internal) == (400, {"error": "UNKNOWN_ACCOUNT"})
        assert await call(b"nope") == (400, {"error": "MALFORMED_JSON"})

    _run(steps)
