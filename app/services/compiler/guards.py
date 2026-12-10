from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Final

from app.schemas.enums import AgeBand, Decision, EntryMode, EventType, Operator, Rail, ReasonCode, Segment, Verdict
from app.schemas.keywords import ALL_KEYWORDS, FEATURES, keyword_type
from app.schemas.rules import AllOf, AnyOf, CompiledRule, Condition, Leaf, NotOf, iter_leaves

UNDEFINED_PREFIX: Final = "undefined."
_UNDEFINED_RE: Final = re.compile(r"undefined\.[a-z0-9_]{1,64}")
_QUOTED_RE: Final = re.compile(r"\"([^\"]*)\"|“([^”]*)”")
_NUMBER_RE: Final = re.compile(r"(?<![\w\-.])-?\d+(?![\w.]\d)")
_ENUM_VALUES: Final = frozenset(
    {v.value for enum in (Rail, Segment, AgeBand, EntryMode, Verdict, EventType) for v in enum}
)

_DECISION_PATTERNS: Final = {
    Decision.APPROVE: re.compile(r"\bapprov(?:e|es|ed|ing)\b", re.I),
    Decision.HOLD: re.compile(r"\b(?:hold|holds|holding|held)\b", re.I),
    Decision.DECLINE: re.compile(r"\bdeclin(?:e|es|ed|ing)\b", re.I),
}
_REASON_PATTERNS: Final = {
    ReasonCode.ACCOUNT_TAKEOVER: re.compile(r"\baccount[\s-]+takeover\b", re.I),
    ReasonCode.MULE_ACTIVITY: re.compile(r"\bmule[\s-]+activity\b", re.I),
    ReasonCode.SOCIAL_ENGINEERING_SCAM: re.compile(r"\bsocial[\s-]+engineering[\s-]+scam\b", re.I),
    ReasonCode.CARD_TESTING: re.compile(r"\bcard[\s-]+testing\b", re.I),
    ReasonCode.DORMANT_REACTIVATION: re.compile(r"\bdormant[\s-]+reactivation\b", re.I),
    ReasonCode.NONE: re.compile(r"\bno[\s-]+fraud[\s-]+reason\b", re.I),
}
_FREEZE_RE: Final = re.compile(r"\bfreez(?:e|es|ing)\s+the\s+account\b|\bfroze(?:n)?\s+the\s+account\b", re.I)
_STOP_RE: Final = re.compile(r"\bany\s+further\s+rules?\b|\bno\s+further\s+rules?\b", re.I)
_CONTINUE_RE: Final = re.compile(r"\bcheck(?:ing)?\s+the\s+rest\b", re.I)


def strip_quoted(text: str) -> str:
    return _QUOTED_RE.sub(" ", text)


def quoted_strings(text: str) -> list[str]:
    return [m.group(1) if m.group(1) is not None else m.group(2) for m in _QUOTED_RE.finditer(text)]


def numbers_in(text: str) -> list[int]:
    return [int(n) for n in _NUMBER_RE.findall(text)]


def _leaf_values(leaf: Leaf) -> list[Any]:
    if leaf.op is Operator.IS_MISSING:
        return []
    return list(leaf.value) if isinstance(leaf.value, list) else [leaf.value]


def detect_outcome(text: str) -> dict[str, Any]:
    plain = strip_quoted(text)
    decisions = {d for d, p in _DECISION_PATTERNS.items() if p.search(plain)}
    reasons = {r for r, p in _REASON_PATTERNS.items() if p.search(plain)}
    stop = bool(_STOP_RE.search(plain))
    keep = bool(_CONTINUE_RE.search(plain))
    return {
        "decision": next(iter(decisions)) if len(decisions) == 1 else None,
        "reason": next(iter(reasons)) if len(reasons) == 1 else None,
        "freeze": bool(_FREEZE_RE.search(plain)),
        "stop": True if stop and not keep else False if keep and not stop else None,
    }


def check_rule(text: str, rule: CompiledRule) -> list[str]:
    problems: list[str] = []
    leaves = list(iter_leaves(rule.when))

    for leaf in leaves:
        if leaf.fact.startswith(UNDEFINED_PREFIX):
            if not _UNDEFINED_RE.fullmatch(leaf.fact):
                problems.append(f"fact {leaf.fact!r}: undefined facts must look like undefined.<snake_case>")
            continue
        if leaf.fact not in ALL_KEYWORDS:
            problems.append(
                f"fact {leaf.fact!r} is not in the keyword table; use the keyword whose meaning matches, "
                "or undefined.<name> if nothing in the table defines it"
            )
            continue
        expected = keyword_type(leaf.fact)
        if leaf.op in (Operator.GT, Operator.GTE, Operator.LT, Operator.LTE) and expected != "int":
            problems.append(f"{leaf.fact} is {expected}; {leaf.op.value} needs an integer fact")
        if leaf.op in (Operator.EQ, Operator.NEQ, Operator.IN, Operator.NOT_IN):
            for value in _leaf_values(leaf):
                kind = "bool" if isinstance(value, bool) else "int" if type(value) is int else "str" if isinstance(value, str) else "null"
                if kind != expected and not re.search(r"\bthe (number|string)\b|\bnull\b", text, re.I):
                    problems.append(
                        f"{leaf.fact} holds {expected} but the value {json.dumps(value)} is {kind}, and the text "
                        "does not name a different type"
                    )
        if leaf.op is Operator.CONTAINS_ANY and expected != "str":
            problems.append(f"{leaf.fact} is {expected}; contains_any needs a string fact")

    plain = strip_quoted(text)
    text_numbers = Counter(numbers_in(plain))
    accounted: set[int] = set()
    rule_ints: set[int] = set()
    rule_strings: list[str] = []
    for leaf in leaves:
        accounted.update(numbers_in(leaf.fact.replace("_", " ")))
        spec = FEATURES.get(leaf.fact)
        if spec is not None and spec.filter is not None and type(spec.filter[2]) is int:
            accounted.add(spec.filter[2])
        for value in _leaf_values(leaf):
            if type(value) is int:
                rule_ints.add(value)
            elif isinstance(value, str):
                rule_strings.append(value)
                accounted.update(numbers_in(value))
    accounted |= rule_ints

    for number in rule_ints:
        if number not in text_numbers and str(number) not in quoted_strings(text):
            problems.append(f"the number {number} is in the rule but not in the text")
    for number in text_numbers:
        if number not in accounted:
            problems.append(f"the number {number} in the text is not used by any value or keyword window")

    quotes = quoted_strings(text)
    for value in rule_strings:
        if value not in quotes and value not in _ENUM_VALUES:
            problems.append(f"the string {json.dumps(value)} is neither quoted in the text nor a published enum value")
    for quote in quotes:
        if quote not in rule_strings:
            problems.append(f"the quoted text {json.dumps(quote)} must appear exactly as a string value")

    outcome = detect_outcome(text)
    if outcome["decision"] is not None and outcome["decision"] != rule.then.decision:
        problems.append(f"the text's decision is {outcome['decision'].value}, not {rule.then.decision.value}")
    if outcome["reason"] is not None and outcome["reason"] != rule.then.reason:
        problems.append(f"the text's reason is {outcome['reason'].value}, not {rule.then.reason.value}")
    if outcome["freeze"] != rule.then.freeze:
        problems.append(f"freeze must be {str(outcome['freeze']).lower()} for this text")
    if outcome["stop"] is not None and outcome["stop"] != rule.stop:
        problems.append(f"stop must be {str(outcome['stop']).lower()} for this text")

    return problems


def enforce_outcome(text: str, rule: CompiledRule) -> CompiledRule:
    outcome = detect_outcome(text)
    then = rule.then
    decision = outcome["decision"] or then.decision
    reason = outcome["reason"] or then.reason
    freeze = outcome["freeze"] and decision is Decision.DECLINE
    stop = rule.stop if outcome["stop"] is None else outcome["stop"]
    if (decision, reason, freeze, stop) == (then.decision, then.reason, then.freeze, rule.stop):
        return rule
    return CompiledRule(id=rule.id, when=rule.when, then=type(then)(decision, reason, freeze), stop=stop)


def canonical(condition: Condition) -> Any:
    match condition:
        case Leaf(fact, op, value):
            return ["leaf", fact, op.value, json.dumps(value, sort_keys=True)]
        case AllOf(children):
            return ["all", sorted((canonical(c) for c in children), key=json.dumps)]
        case AnyOf(children):
            return ["any", sorted((canonical(c) for c in children), key=json.dumps)]
        case NotOf(child):
            return ["not", canonical(child)]
    raise TypeError(condition)


def rule_signature(rule: CompiledRule) -> str:
    return json.dumps(
        [canonical(rule.when), rule.then.decision.value, rule.then.reason.value, rule.then.freeze, rule.stop]
    )


def _sanitize(condition: Condition) -> Condition:
    match condition:
        case Leaf(fact, op, value):
            if fact in ALL_KEYWORDS or _UNDEFINED_RE.fullmatch(fact):
                return condition
            name = re.sub(r"[^a-z0-9_]+", "_", fact.lower()).strip("_")[:64] or "unknown"
            return Leaf(f"{UNDEFINED_PREFIX}{name}", op, value)
        case AllOf(children):
            return AllOf(tuple(_sanitize(c) for c in children))
        case AnyOf(children):
            return AnyOf(tuple(_sanitize(c) for c in children))
        case NotOf(child):
            return NotOf(_sanitize(child))
    raise TypeError(condition)


def sanitize_facts(rule: CompiledRule) -> CompiledRule:
    return CompiledRule(id=rule.id, when=_sanitize(rule.when), then=rule.then, stop=rule.stop)
