from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.schemas.enums import Decision, Operator, ReasonCode
from app.schemas.events import MISSING
from app.schemas.rules import AllOf, AnyOf, CompiledRule, CompiledRuleset, Condition, Leaf, NotOf

_SEVERITY = {Decision.APPROVE: 0, Decision.HOLD: 1, Decision.DECLINE: 2}


def _kind(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if type(value) is int:
        return "int"
    if isinstance(value, str):
        return "str"
    return None


def _same(a: Any, b: Any) -> bool:
    kind = _kind(a)
    return kind is not None and kind == _kind(b) and a == b


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower()


def evaluate_leaf(leaf: Leaf, fact: Any) -> bool:
    op = leaf.op
    if op is Operator.IS_MISSING:
        return fact is MISSING or fact is None
    if fact is MISSING or fact is None:
        return False
    value = leaf.value
    match op:
        case Operator.EQ:
            return _same(fact, value)
        case Operator.NEQ:
            kind = _kind(fact)
            return kind is not None and kind == _kind(value) and fact != value
        case Operator.GT | Operator.GTE | Operator.LT | Operator.LTE:
            if _kind(fact) != "int" or _kind(value) != "int":
                return False
            if op is Operator.GT:
                return fact > value
            if op is Operator.GTE:
                return fact >= value
            if op is Operator.LT:
                return fact < value
            return fact <= value
        case Operator.IN | Operator.NOT_IN:
            if not isinstance(value, list) or _kind(fact) is None:
                return False
            found = any(_same(fact, element) for element in value)
            return found if op is Operator.IN else not found
        case Operator.CONTAINS_ANY:
            if not isinstance(value, list) or not isinstance(fact, str):
                return False
            haystack = _fold(fact)
            return any(isinstance(n, str) and _fold(n) in haystack for n in value)
    return False


def evaluate(condition: Condition, read: Callable[[str], Any]) -> bool:
    match condition:
        case Leaf():
            return evaluate_leaf(condition, read(condition.fact))
        case AllOf(children):
            return all(evaluate(child, read) for child in children)
        case AnyOf(children):
            return any(evaluate(child, read) for child in children)
        case NotOf(child):
            return not evaluate(child, read)
    return False


@dataclass(slots=True)
class EngineResult:
    decision: Decision
    reason_codes: list[ReasonCode]
    matched: list[CompiledRule] = field(default_factory=list)

    @property
    def matched_ids(self) -> list[str]:
        return [rule.id for rule in self.matched]

    @property
    def freeze(self) -> bool:
        return self.decision is Decision.DECLINE and any(
            rule.then.decision is Decision.DECLINE and rule.then.freeze for rule in self.matched
        )


class RuleEngine:
    def run(self, ruleset: CompiledRuleset, read: Callable[[str], Any]) -> EngineResult:
        matched: list[CompiledRule] = []
        for rule in ruleset.rules:
            if evaluate(rule.when, read):
                matched.append(rule)
                if rule.stop:
                    break

        if not matched:
            return EngineResult(ruleset.default_decision, [ruleset.default_reason])

        decision = max(matched, key=lambda rule: _SEVERITY[rule.then.decision]).then.decision
        reasons: list[ReasonCode] = []
        for rule in matched:
            if rule.then.decision is not decision:
                continue
            if rule.then.reason is not ReasonCode.NONE and rule.then.reason not in reasons:
                reasons.append(rule.then.reason)
        return EngineResult(decision, reasons or [ReasonCode.NONE], matched)
