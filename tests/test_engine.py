import asyncio
import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.repositories.rule_cache import InMemoryRuleCache
from app.repositories.sessions import InMemorySessionRepository
from app.schemas.enums import Operator
from app.schemas.events import MISSING
from app.schemas.rules import CompiledRuleset, Leaf, Ruleset, parse_compiled_rule
from app.services.bank import BankService
from app.services.compiler.guards import check_rule, detect_outcome
from app.services.compiler.service import RuleCompilerService
from app.services.decide import DecideService
from app.services.facts import FactService
from app.services.rule_engine import RuleEngine, evaluate_leaf
from app.services.validation import EventValidator
from tests.test_contract import R2_COMPILED

NIGHT_0 = json.loads((Path(__file__).parent / "fixtures" / "night_0.json").read_text())
EVENTS = {d["event"]["seq"]: d["event"] for d in NIGHT_0["deliveries"]}
EXPECTED = {d["event"]["seq"]: (d["status"], d["body"]) for d in NIGHT_0["deliveries"]}
TEXTS = {
    rule["text"]: compiled
    for ruleset in (EVENTS[1]["config"]["rules"], EVENTS[5]["rules"])
    for rule, compiled in zip(
        ruleset["rules"], R2_COMPILED if len(ruleset["rules"]) == 2 else R2_COMPILED[:1], strict=True
    )
}


class TableCompiler:
    def prewarm(self, ruleset: Ruleset) -> None:
        pass

    def provisional(self, ruleset: Ruleset) -> CompiledRuleset | None:
        return None

    def __init__(self, table: dict[str, dict[str, Any]], fail_versions: set[str] | None = None) -> None:
        self.table = table
        self.fail_versions = fail_versions or set()

    async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
        if ruleset.version in self.fail_versions:
            raise RuntimeError("cannot compile")
        rules = tuple(parse_compiled_rule({**self.table[r.text], "id": r.id}, r.id) for r in ruleset.evaluation_order())
        return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, rules)


def make_service(compiler: Any = None, gap_ms: int | None = None) -> DecideService:
    return DecideService(
        InMemorySessionRepository(),
        EventValidator(),
        BankService(FactService(), RuleEngine()),
        compiler=compiler or TableCompiler(TEXTS),
        compile_wait_seconds=2.0,
        response_deadline_seconds=7.5,
    )


def enc(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj).encode()


def strip_explanation(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "explanation"}


async def replay(service: DecideService, deliveries: list[dict[str, Any]], waves: list[dict[str, Any]]) -> dict[int, Any]:
    results: dict[int, Any] = {}
    index = 0
    while index < len(deliveries):
        delivery = deliveries[index]
        if delivery["wave"] == "ooo":
            block = delivery["block"]
            group = [d for d in deliveries if d["wave"] == "ooo" and d.get("block") == block]
            by_seq = {d["event"]["seq"]: d for d in group}
            order = waves[block]["order"]

            async def send(seq: int, delay: float) -> None:
                await asyncio.sleep(delay)
                results[seq] = await service.handle(enc(by_seq[seq]["event"]))

            await asyncio.gather(*(send(seq, i * 0.05) for i, seq in enumerate(order)))
            index += len(group)
        else:
            results[delivery["event"]["seq"]] = await service.handle(enc(delivery["event"]))
            index += 1
    return results


def test_night0_full_replay_matches_expected() -> None:
    service = make_service()
    results = asyncio.run(replay(service, NIGHT_0["deliveries"], NIGHT_0["waves"]))
    for seq, (status, body) in EXPECTED.items():
        got_status, got_body = results[seq]
        assert got_status == status, seq
        assert strip_explanation(got_body) == strip_explanation(body), seq
    assert results[6][1]["explanation"] == EXPECTED[6][1]["explanation"]


@pytest.mark.parametrize(
    ("hold_stops", "expected_decision", "expected_rules", "expected_reasons", "expected_freeze"),
    [
        (False, "DECLINE", ["A", "H", "D"], ["ACCOUNT_TAKEOVER"], True),
        (True, "HOLD", ["A", "H"], ["SOCIAL_ENGINEERING_SCAM"], False),
    ],
)
def test_strongest_matching_decision_wins_until_a_match_stops_evaluation(
    hold_stops: bool,
    expected_decision: str,
    expected_rules: list[str],
    expected_reasons: list[str],
    expected_freeze: bool,
) -> None:
    ruleset = Ruleset.from_json({
        "version": "R",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": "D", "priority": 20, "enabled": True, "text": "decline"},
            {"id": "H", "priority": 10, "enabled": True, "text": "hold"},
            {"id": "A", "priority": 10, "enabled": True, "text": "approve"},
        ],
    })
    table = {
        "approve": {"when": {"all": []}, "then": {"decision": "APPROVE", "reason": "NONE"}, "stop": False},
        "hold": {
            "when": {"all": []}, "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM"}, "stop": hold_stops,
        },
        "decline": {
            "when": {"all": []}, "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True,
        },
    }
    compiled = asyncio.run(TableCompiler(table).compile(ruleset))
    result = RuleEngine().run(compiled, lambda _: MISSING)

    assert result.decision == expected_decision
    assert result.matched_ids == expected_rules
    assert result.reason_codes == expected_reasons
    assert result.freeze == expected_freeze


def test_night0_reverse_order_and_duplicates() -> None:
    async def run() -> dict[int, Any]:
        service = make_service()
        out: dict[int, Any] = {}
        out[1] = await service.handle(enc(EVENTS[1]))

        async def send(seq: int, delay: float) -> None:
            await asyncio.sleep(delay)
            out[seq] = await service.handle(enc(EVENTS[seq]))

        await asyncio.gather(*(send(seq, 0.02 * i) for i, seq in enumerate([7, 6, 5, 4, 3, 2, 6, 3])))
        out["dup6"] = await service.handle(enc(EVENTS[6]))
        changed = copy.deepcopy(EVENTS[6])
        changed["amount"] = 15001
        out["mismatch6"] = await service.handle(enc(changed))
        return out

    out = asyncio.run(run())
    for seq in range(1, 8):
        assert strip_explanation(out[seq][1]) == strip_explanation(EXPECTED[seq][1]), seq
    assert out["dup6"] == out[6]
    assert out["mismatch6"] == (409, {"error": "PAYLOAD_MISMATCH"})


def test_gap_timeout_gives_up_and_late_copy_is_stale() -> None:
    async def run() -> dict[str, Any]:
        start = copy.deepcopy(EVENTS[1])
        start["config"]["gap_timeout_ms"] = 200
        service = make_service()
        out: dict[str, Any] = {"start": await service.handle(enc(start))}
        out["seq3"] = await service.handle(enc(EVENTS[3]))
        out["seq2_late"] = await service.handle(enc(EVENTS[2]))
        return out

    out = asyncio.run(run())
    assert out["seq3"] == EXPECTED[3]
    assert out["seq2_late"] == (409, {"error": "STALE_SEQ"})


def test_compile_failure_on_start_uses_default_and_answers_422() -> None:
    async def run() -> list[Any]:
        service = make_service(TableCompiler(TEXTS, fail_versions={"R-1"}))
        first = await service.handle(enc(EVENTS[1]))
        duplicate = await service.handle(enc(EVENTS[1]))
        return [first, duplicate]

    first, duplicate = asyncio.run(run())
    assert first == (422, {"error": "COMPILATION_FAILED"})
    assert duplicate == first


def _session_with(events: list[dict[str, Any]], rules: list[dict[str, Any]], balance: int = 80000, capacity: int = 5):
    texts = {f"text {i}": {k: v for k, v in r.items() if k != "id"} for i, r in enumerate(rules)}
    start = copy.deepcopy(EVENTS[1])
    start["config"]["hold_capacity_per_hour"] = capacity
    start["config"]["accounts"] = [
        {"account_id": "A-113", "customer_id": "C-113", "balance": balance},
        {"account_id": "A-200", "customer_id": "C-200", "balance": 0},
    ]
    start["config"]["rules"] = {
        "version": "T",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {"id": r["id"], "priority": 10 + i, "enabled": True, "text": f"text {i}"} for i, r in enumerate(rules)
        ],
    }

    async def run() -> list[Any]:
        service = make_service(TableCompiler(texts))
        out = [await service.handle(enc(start))]
        for seq, event in enumerate(events, start=2):
            out.append(await service.handle(enc({**event, "seq": seq})))
        return out

    return asyncio.run(run())


def _transfer(minute: int, amount: int, rail: str = "NPSB", payee: str = "X-771", **extra: Any) -> dict[str, Any]:
    event = copy.deepcopy(EVENTS[6])
    ts = f"2026-12-10T23:{minute:02d}:00+06:00"
    event.update({"ts": ts, "received_at": ts, "amount": amount, "rail": rail, **extra})
    event["counterparty"] = {**event["counterparty"], "account_id": payee}
    return event


def _verdict(minute: int, ref_seq: int, verdict: str) -> dict[str, Any]:
    ts = f"2026-12-10T23:{minute:02d}:00+06:00"
    return {
        "session_id": "S-014",
        "type": "ANALYST_VERDICT",
        "ts": ts,
        "received_at": ts,
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


HOLD_BIG = {
    "id": "H",
    "when": {"fact": "event.amount", "op": "gte", "value": 10000},
    "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
    "stop": False,
}
DECLINE_FREEZE = {
    "id": "D",
    "when": {"fact": "event.amount", "op": "gte", "value": 60000},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        (["NONE", "MULE_ACTIVITY", "NONE", "ACCOUNT_TAKEOVER", "MULE_ACTIVITY"], ["MULE_ACTIVITY", "ACCOUNT_TAKEOVER"]),
        (["NONE", "NONE"], ["NONE"]),
    ],
)
def test_none_is_returned_only_when_it_is_the_only_reason(reasons, expected) -> None:
    rules = [
        {
            "id": f"R-{index}",
            "when": {"all": []},
            "then": {"decision": "DECLINE", "reason": reason},
            "stop": False,
        }
        for index, reason in enumerate(reasons)
    ]
    _, (status, body) = _session_with([_transfer(0, 5000)], rules)
    assert status == 200
    assert body["reason_codes"] == expected
    assert body["matched_rules"] == [rule["id"] for rule in rules]


def test_hold_capacity_and_verdicts() -> None:
    out = _session_with(
        [
            _transfer(1, 10000),
            _transfer(2, 10000),
            _transfer(3, 10000),
            _verdict(4, 2, "FRAUD"),
            _verdict(5, 3, "LEGIT"),
            _verdict(6, 2, "LEGIT"),
            _transfer(7, 100, payee="X-771"),
        ],
        [HOLD_BIG, {"id": "CF", "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                    "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": False}],
        capacity=2,
    )
    assert out[1][1]["decision"] == "HOLD" and out[1][1]["balance_after"] == 70000
    assert out[2][1]["decision"] == "HOLD" and out[2][1]["balance_after"] == 60000
    assert out[3][1]["decision"] == "APPROVE"
    assert out[3][1]["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert out[3][1]["matched_rules"] == ["H"]
    assert out[3][1]["balance_after"] == 50000
    assert out[7][1]["decision"] == "DECLINE"
    assert out[7][1]["facts"] == {"counterparty.confirmed_fraud": True}
    assert out[7][1]["balance_after"] == 60000


def test_freeze_and_frozen_account_and_insufficient_funds() -> None:
    out = _session_with(
        [
            _transfer(1, 90000),
            _transfer(2, 70000),
            _transfer(3, 100),
            {**copy.deepcopy(EVENTS[6]), "type": "SALARY_CREDIT", "source": "ACME", "ts": "2026-12-10T23:04:00+06:00",
             "received_at": "2026-12-10T23:04:00+06:00"},
        ],
        [DECLINE_FREEZE],
    )
    assert out[1][1] == {
        "decision": "DECLINE",
        "reason_codes": ["INSUFFICIENT_FUNDS"],
        "matched_rules": [],
        "actions": [],
        "balance_after": 80000,
        "explanation": out[1][1]["explanation"],
    }
    assert out[2][1]["decision"] == "DECLINE"
    assert out[2][1]["actions"] == [{"type": "FREEZE", "account_id": "A-113"}]
    assert out[3][1]["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert out[4][1]["decision"] == "APPROVE" and out[4][1]["balance_after"] == 95000


def test_internal_transfer_credits_receiver() -> None:
    out = _session_with(
        [_transfer(1, 5000, rail="INTERNAL", payee="A-200"), _transfer(2, 5000, rail="INTERNAL", payee="A-404")],
        [],
    )
    assert out[1][1]["decision"] == "APPROVE" and out[1][1]["balance_after"] == 75000
    assert out[2] == (400, {"error": "UNKNOWN_ACCOUNT"})


@pytest.mark.parametrize(
    ("op", "value", "fact", "expected"),
    [
        ("eq", 1, True, False),
        ("eq", True, True, True),
        ("neq", "BD", MISSING, False),
        ("not_in", ["BD"], MISSING, False),
        ("not_in", [], "BD", True),
        ("in", [], "BD", False),
        ("in", ["1"], 1, False),
        ("gte", 5, "7", False),
        ("gt", 5, True, False),
        ("contains_any", ["INVEST"], "invest bonus", True),
        ("contains_any", [""], "x", True),
        ("contains_any", [], "x", False),
        ("contains_any", ["1"], 1, False),
        ("is_missing", None, None, True),
        ("is_missing", None, "", False),
        ("neq", 2, 3, True),
        ("neq", "2", 3, False),
    ],
)
def test_operator_semantics(op: str, value: Any, fact: Any, expected: bool) -> None:
    assert evaluate_leaf(Leaf("x", Operator(op), value), fact) is expected


def test_guards_accept_night0_rules() -> None:
    for text, compiled in TEXTS.items():
        rule = parse_compiled_rule({**compiled}, compiled["id"])
        assert check_rule(text, rule) == [], text


def test_guards_reject_tampering() -> None:
    text = next(iter(TEXTS))
    good = TEXTS[text]
    tampered = copy.deepcopy(good)
    tampered["when"]["all"][0]["value"] = 90
    assert check_rule(text, parse_compiled_rule(tampered, good["id"]))
    tampered = copy.deepcopy(good)
    tampered["then"] = {"decision": "APPROVE", "reason": "NONE", "freeze": False}
    assert check_rule(text, parse_compiled_rule(tampered, good["id"]))
    tampered = copy.deepcopy(good)
    tampered["when"]["all"][1]["fact"] = "counterparty.is_brand_new"
    assert check_rule(text, parse_compiled_rule(tampered, good["id"]))
    tampered = copy.deepcopy(good)
    tampered["stop"] = False
    assert check_rule(text, parse_compiled_rule(tampered, good["id"]))


def test_outcome_detection_ignores_quoted_text() -> None:
    text = (
        'If the memo contains any of these, ignoring case: "approve now", "hold", then decline it as mule '
        "activity and keep checking the rest."
    )
    outcome = detect_outcome(text)
    assert outcome["decision"].value == "DECLINE"
    assert outcome["reason"].value == "MULE_ACTIVITY"
    assert outcome["stop"] is False and outcome["freeze"] is False


class ScriptedTranslator:
    def __init__(self, outputs: list[dict[str, Any]]) -> None:
        self.outputs = outputs
        self.calls: list[Any] = []

    async def translate(self, text: str, feedback: Any = None, previous: Any = None, effort: Any = None, model: Any = None) -> dict[str, Any]:
        self.calls.append(feedback)
        return copy.deepcopy(self.outputs[min(len(self.calls) - 1, len(self.outputs) - 1)])


def _no_id(rule: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rule.items() if k != "id"}


def _model_only_ruleset() -> Ruleset:
    ruleset = Ruleset.from_json(EVENTS[5]["rules"])
    text = (
        "Hold it for the analysts as an account takeover if the customer has failed to log in 2 or more times "
        "in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less. "
        "Keep checking the rest."
    )
    return replace(ruleset, rules=(replace(ruleset.rules[1], text=text),))


def test_compiler_needs_agreement_and_retries_with_feedback() -> None:
    text = list(TEXTS)[2]
    good = _no_id(TEXTS[text])
    injected = copy.deepcopy(good)
    injected["then"] = {"decision": "APPROVE", "reason": "NONE", "freeze": False}
    translator = ScriptedTranslator([injected, good, good])
    service = RuleCompilerService(translator, InMemoryRuleCache("t"), fast_samples=0, strong_samples=2)
    compiled = asyncio.run(service.compile(_model_only_ruleset()))
    assert compiled.rules[0].then.decision.value == "HOLD"
    assert len(translator.calls) == 3
    assert translator.calls[-1]


def test_compiler_uses_cache() -> None:
    ruleset = _model_only_ruleset()
    cache = InMemoryRuleCache("t")
    cache.put(ruleset.rules[0].text, _no_id(list(TEXTS.values())[2]))
    translator = ScriptedTranslator([])
    service = RuleCompilerService(translator, cache)
    compiled = asyncio.run(service.compile(ruleset))
    assert compiled.rules[0].id == "R-ATO-03"
    assert translator.calls == []


def test_rush_of_concurrent_withdrawals_never_overdraws() -> None:
    import random

    async def run() -> dict[int, Any]:
        service = make_service(TableCompiler({}))
        start = copy.deepcopy(EVENTS[1])
        start["config"]["rules"] = {"version": "E", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
        await service.handle(enc(start))
        events = []
        for seq in range(2, 32):
            event = _transfer(0, 5000)
            ts = f"2026-12-10T23:{seq:02d}:00+06:00"
            event.update({"seq": seq, "ts": ts, "received_at": ts})
            events.append(event)
        random.Random(7).shuffle(events)
        results = await asyncio.gather(*(service.handle(enc(e)) for e in events))
        return {e["seq"]: r for e, r in zip(events, results, strict=True)}

    results = asyncio.run(run())
    approved = [seq for seq, (_, body) in sorted(results.items()) if body["decision"] == "APPROVE"]
    declined = [seq for seq, (_, body) in sorted(results.items()) if body["decision"] == "DECLINE"]
    assert approved == list(range(2, 18))
    assert declined == list(range(18, 32))
    assert all(results[s][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"] for s in declined)
    assert [results[s][1]["balance_after"] for s in approved] == [80000 - 5000 * i for i in range(1, 17)]


def test_concurrent_nights_are_isolated() -> None:
    async def run() -> list[Any]:
        service = make_service()

        async def night(suffix: str) -> dict[int, Any]:
            out = {}
            for seq in range(1, 8):
                out[seq] = await service.handle(enc({**EVENTS[seq], "session_id": f"S-014{suffix}"}))
            return out

        return await asyncio.gather(*(night(f"-{i}") for i in range(5)))

    for out in asyncio.run(run()):
        for seq in range(1, 8):
            assert strip_explanation(out[seq][1]) == strip_explanation(EXPECTED[seq][1])


def test_verdict_edge_cases_have_no_money_effect() -> None:
    out = _session_with(
        [
            _transfer(1, 10000),
            _verdict(2, 9, "FRAUD"),
            _verdict(3, 2, "LEGIT"),
            _verdict(4, 2, "FRAUD"),
            _transfer(5, 100, payee="X-999"),
            _verdict(6, 3, "FRAUD"),
            _transfer(7, 100),
        ],
        [HOLD_BIG, {"id": "CF", "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                    "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"}, "stop": False}],
    )
    assert out[1][1]["decision"] == "HOLD" and out[1][1]["balance_after"] == 70000
    assert all(out[i] == (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}) for i in (2, 3, 4, 6))
    assert out[5][1]["decision"] == "APPROVE" and out[5][1]["balance_after"] == 69900
    assert out[7][1]["decision"] == "DECLINE"
    assert out[7][1]["balance_after"] == 69900


def test_facts_echo_features_of_enabled_rules_only_with_null_for_missing() -> None:
    rules = [
        {"id": "A", "when": {"all": [{"fact": "f.card_30m", "op": "gte", "value": 1},
                                     {"fact": "undefined.risk_score", "op": "gte", "value": 5},
                                     {"fact": "event.memo", "op": "is_missing", "value": None},
                                     {"fact": "txn.geo_is_home", "op": "eq", "value": False}]},
         "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False},
    ]
    out = _session_with([_transfer(1, 100)], rules)
    assert out[1][1]["facts"] == {"f.card_30m": None, "txn.geo_is_home": False}
    assert out[1][1]["decision"] == "APPROVE" and out[1][1]["matched_rules"] == []
