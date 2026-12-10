from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Final

from app.schemas.enums import AgeBand, Decision, EntryMode, EventType, Operator, Rail, ReasonCode, Segment, Verdict
from app.schemas.keywords import ALL_KEYWORDS, FEATURES, keyword_type
from app.schemas.rules import AllOf, AnyOf, CompiledRule, Condition, Leaf, NotOf, iter_leaves
from app.services.compiler.bindings import (
    BOUNDARIES,
    BOUND_RE,
    QUOTED_TEXT,
    balance_bindings,
    first_paid_bindings,
    history_bindings,
    text_bindings,
)

UNDEFINED_PREFIX: Final = "undefined."
_UNDEFINED_RE: Final = re.compile(r"undefined\.[a-z0-9_]{1,64}")
_QUOTED_RE: Final = re.compile(QUOTED_TEXT)
_NUMBER_RE: Final = re.compile(r"(?<![\w\-.])-?\d+(?![\w.]\d)")
_AMOUNT_PREFIX_RE: Final = re.compile(
    r"\b(?:the(?: current| requested| transaction| payment)?|this (?:event|payment|transfer)['’]s|its)"
    r" amount\s+(?:is\s+)?$",
    re.I,
)
_AGE_RE: Final = re.compile(
    r"\b(?:aged|age band(?: is)?|(?:is|are|of|at|with an?)\s+age(?: band)?(?: of)?|age(?: band)? of)\s+"
    r"(?:from\s+)?(?:(?P<older>(?:at least\s+60\b|60\s*(?:\+|or more\b|or older\b))"
    r"(?:\s+years?(?:\s+old)?\b)?)"
    r"|(?P<minimum>18|26|36|46)\s*(?:[-–—]|to\s+|through\s+)(?P<maximum>25|35|45|59)\b)"
    r"|\b(?P<years>60\s+(?:or more|or older)\s+years?(?:\s+old)?\b|60\s+years?(?:\s+old)?\s+or\s+(?:more|older)\b)",
    re.I,
)
_HISTORIC_RE: Final = re.compile(r"\b(?:latest|last|previous|prior|most recent|earlier)\b", re.I)
_HISTORIC_FIELDS: Final = frozenset({"event.memo", "event.method"})
_RELATIVE_RE: Final = re.compile(r"\s*(?:%|per\s*cent|percent|times)\b|.*(?:%|per\s*cent|percent)", re.I)
_OPERATOR_PHRASES: Final = {
    Operator.EQ: re.compile(r"\b(?:is equal to|equals)\b", re.I),
    Operator.NEQ: re.compile(r"\b(?:is not equal to|is something other than)\b", re.I),
    Operator.IN: re.compile(r"\bis one of\b", re.I),
    Operator.NOT_IN: re.compile(r"\bis none of\b", re.I),
    Operator.CONTAINS_ANY: re.compile(r"\bcontains any of these\b", re.I),
    Operator.IS_MISSING: re.compile(r"\bis missing or null\b", re.I),
}
_NOT_RE: Final = re.compile(r"\bit is not the case that\b", re.I)
_GROUP_PHRASES: Final = {
    AllOf: re.compile(
        r"\b(?:all of these(?: conditions)?(?: hold)?\s*:|all of an empty list of conditions\b"
        r"|(?:two|three|four|five) things(?: are all true| come together)?\s*:)"
        r"|^\s*if\s+(?:it is not the case that\s+)?both\b(?!\s+(?:of|ends?)\b)",
        re.I,
    ),
    AnyOf: re.compile(
        r"\b(?:any one of these(?: conditions)?(?: holds?)?\s*:|any of an empty list of conditions\b)"
        r"|\beither\b(?!\s+of\b)",
        re.I,
    ),
    NotOf: _NOT_RE,
}
_ANY_EVIDENCE: Final = re.compile(
    r"\beither\b|\bany one of\b|\bat least one of\b|\bone of the following\b|\bany of (?:these|the following)\b"
    r"|\b(?:any|one) of an empty list of conditions\b|\bor\b",
    re.I,
)
_BOUND_OR_RE: Final = re.compile(r"\bor (?:more|less|older|null|bill payments?)\b", re.I)
_EMPTY_ALL_RE: Final = re.compile(r"\ball of an empty list of conditions\b", re.I)
_EMPTY_ANY_RE: Final = re.compile(r"\b(?:any|one) of an empty list of conditions\b", re.I)
_NOT_SCOPE_RE: Final = re.compile(
    r"\bit is not the case that\s+(?:(?P<all>both\b(?!\s+of\b)|all of\b|(?:two|three|four|five) things\b)"
    r"|(?P<any>either\b|any one of\b|at least one of\b|any of an empty list of conditions\b))?",
    re.I,
)
_NESTED_GROUPS: Final = {
    (AllOf, AnyOf): re.compile(r"\bboth\s+either\b", re.I),
    (AnyOf, AllOf): re.compile(r"\beither\s+both\b", re.I),
}
_FACT_EVIDENCE: Final = {
    "f.mins_since_sim_swap": re.compile(r"\bSIM\b", re.I),
    "f.mins_since_reset": re.compile(r"\breset", re.I),
    "f.last_reset_method": re.compile(r"\breset", re.I),
    "f.mins_since_device_change": re.compile(r"\bdevice", re.I),
    "f.new_device": re.compile(r"\bdevice", re.I),
    "f.mins_since_fail": re.compile(r"\bfail|\bunsuccessful|\bdid not work|\bdidn['’]t work", re.I),
    "f.mins_since_login": re.compile(r"\blog(?:ged)?[\s-]*in", re.I),
    "f.mins_since_out": re.compile(r"\boutgoing payment", re.I),
    "counterparty.mins_since_beneficiary_add": re.compile(r"\bbeneficiar|\bsaved\b|\badded\b", re.I),
    "counterparty.confirmed_fraud": re.compile(r"\bconfirm|\bfraudster", re.I),
    "txn.amount_pct_of_monthly_avg": re.compile(r"\bpercent|%|\bper cent|\bmonthly|\baverage", re.I),
    "event.customer.last_active_days": re.compile(r"\bactive|\bdormant|\bactivity|\bused\b", re.I),
    "event.customer.account_age_days": re.compile(r"\bopened|\bold\b|\bage of the account|\baccount age|\bexisted", re.I),
    "event.amount": re.compile(
        r"\bamount|\btaka\b|\b(?:payment|transfer|cash-out|bill|charge|purchase|transaction)s? of\b|\bsum\b|\bvalue\b",
        re.I,
    ),
    "event.customer.avg_monthly_out": re.compile(r"\bmonthly|\baverage", re.I),
    "event.customer.age_band": re.compile(r"\bage|\baged\b|\byears old\b|\d\s*[-–]\s*\d|60\s*\+", re.I),
    "event.customer.segment": re.compile(
        r"\bsegment|\bstudent|\bsalaried|\bbusiness|\belderly|\bexpat|\bgeneral", re.I
    ),
}
_TEXT_DEMANDS: Final = (
    (re.compile(r"\b(?:average monthly|monthly average)\b", re.I),
     frozenset({"txn.amount_pct_of_monthly_avg", "event.customer.avg_monthly_out"})),
    (re.compile(r"\bconfirmed\b.{0,60}\bfraudster|\bfraudster\b", re.I), frozenset({"counterparty.confirmed_fraud"})),
    (re.compile(r"\bbeneficiary\b", re.I),
     frozenset({"counterparty.mins_since_beneficiary_add", "event.beneficiary.account_id",
                "event.beneficiary.bank", "event.beneficiary.name"})),
)
_ENUM_WORDS: Final = (
    (re.compile(r"\bRTGS\b"), "RTGS"),
    (re.compile(r"\bNPSB\b"), "NPSB"),
    (re.compile(r"\bBEFTN\b"), "BEFTN"),
    (re.compile(r"\belderly\b", re.I), "ELDERLY"),
    (re.compile(r"\bsalaried\b", re.I), "SALARIED"),
    (re.compile(r"\bstudents?\b", re.I), "STUDENT"),
    (re.compile(r"\bexpat", re.I), "EXPAT_FAMILY"),
    (re.compile(r"\bonline\b", re.I), "ONLINE"),
    (re.compile(r"\bpoint of sale\b|\bPOS\b"), "POS"),
)
_ENUM_DOMAINS: Final = {
    "event.rail": frozenset(r.value for r in Rail),
    "event.customer.segment": frozenset(v.value for v in Segment),
    "event.customer.age_band": frozenset(v.value for v in AgeBand),
    "event.entry_mode": frozenset(v.value for v in EntryMode),
    "event.verdict": frozenset(v.value for v in Verdict),
    "event.type": frozenset(v.value for v in EventType),
}
_NEGATED_RE: Final = re.compile(r"\b(?:not|never|no|n['’]t|without|un\w+)\b", re.I)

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
_FREEZE_RE: Final = re.compile(
    r"\bfreez(?:e|es|ing)\s+(?:the\s+|this\s+|that\s+|their\s+|its\s+|his\s+|her\s+)?"
    r"(?:(?:customer|sender|payer|source)['’]s\s+|sending\s+|source\s+|customer\s+)?account\b"
    r"|\bfroze(?:n)?\s+the\s+account\b"
    r"|\baccount\s+(?:(?:is|gets|get|be|being|should\s+be|will\s+be|must\s+be)\s+)?frozen\b",
    re.I,
)
_STOP_RE: Final = re.compile(r"\bany\s+further\s+rules?\b|\bno\s+further\s+rules?\b", re.I)
_CONTINUE_RE: Final = re.compile(r"\bcheck(?:ing)?\s+the\s+rest\b", re.I)


def strip_quoted(text: str) -> str:
    return _QUOTED_RE.sub(" ", text)


def quoted_strings(text: str) -> list[str]:
    values = []
    for match in _QUOTED_RE.finditer(text):
        literal = match[0]
        if literal.startswith('"') and "\\" in literal:
            try:
                values.append(json.loads(literal))
                continue
            except ValueError:
                pass
        values.append(literal[1:-1])
    return values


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


def _groups(condition: Condition) -> Counter[type]:
    counts: Counter[type] = Counter()
    match condition:
        case NotOf(child):
            counts.update(_groups(child))
            counts[NotOf] += 1
        case AllOf(children) | AnyOf(children):
            for child in children:
                counts.update(_groups(child))
            counts[type(condition)] += 1
    return counts


def _typed_value(value: Any) -> Any:
    if isinstance(value, list):
        return frozenset((type(element), element) for element in value)
    return type(value), value


def _check_fact_bindings(text: str, plain: str, leaves: list[Leaf], *, include_advisory: bool = True) -> list[str]:
    problems: list[str] = []
    historic = _HISTORIC_RE.search(plain) is not None
    expectations = (
        *(
            leaf for leaf in text_bindings(text)
            if include_advisory or not (historic and leaf.fact in _HISTORIC_FIELDS)
        ),
        *balance_bindings(plain),
        *first_paid_bindings(plain),
    )
    for expected in expectations:
        if not any(
            leaf.fact == expected.fact
            and leaf.op is expected.op
            and _typed_value(leaf.value) == _typed_value(expected.value)
            for leaf in leaves
        ):
            problems.append(f"the stated comparison must use {expected.fact} {expected.op.value}")
    for binding in history_bindings(plain):
        if binding.operator is None and not include_advisory:
            continue

        def matches(leaf: Leaf) -> bool:
            right_fact = (
                leaf.fact == binding.fact if binding.fact is not None else bool(_UNDEFINED_RE.fullmatch(leaf.fact))
            )
            if binding.operator is None:
                return right_fact
            return right_fact and leaf.op is binding.operator and leaf.value == binding.value

        if not any(matches(leaf) for leaf in leaves):
            fact = binding.fact or f"a missing fact for the unpublished {binding.minutes}-minute feature"
            comparison = f" {binding.operator.value} {binding.value}" if binding.operator is not None else ""
            problems.append(f"the described history feature must use {fact}{comparison}")
    return problems


def _check_condition_words(
    plain: str, rule: CompiledRule, leaves: list[Leaf], *, include_advisory: bool
) -> list[str]:
    problems: list[str] = []
    named_ages = set()
    for match in _AGE_RE.finditer(plain):
        band = "60+" if match["older"] or match["years"] else f"{match['minimum']}-{match['maximum']}"
        if band in _ENUM_VALUES:
            named_ages.add(band)
    age_values = {
        value for leaf in leaves
        if leaf.fact == "event.customer.age_band"
        for value in _leaf_values(leaf) if isinstance(value, str)
    }
    if include_advisory:
        for band in sorted(named_ages - age_values):
            problems.append(f"the customer's age band must retain the enum value {band!r}")

    comparison_text = _AGE_RE.sub(lambda match: " " * len(match[0]), plain)
    numeric_leaves = Counter(
        (leaf.op, leaf.value) for leaf in leaves if type(leaf.value) is int
    )
    amount_leaves = {
        (leaf.op, leaf.value) for leaf in leaves if leaf.fact == "event.amount" and type(leaf.value) is int
    }
    feature_filters = [
        spec.filter for leaf in leaves
        if (spec := FEATURES.get(leaf.fact)) is not None and spec.filter is not None
    ]
    for field, operator, value in feature_filters:
        if type(value) is int:
            bound = (Operator(operator), value)
            numeric_leaves[bound] += 1
            if field == "amount":
                amount_leaves.add(bound)
    text_bounds: Counter[tuple[Operator, int]] = Counter()
    for match in BOUND_RE.finditer(comparison_text):
        phrase = (match["prefix"] or match["suffix"]).lower()
        value = int(match["right"] or match["left"])
        bound = (BOUNDARIES[phrase], value)
        text_bounds[bound] += 1
        preceding = comparison_text[max(0, match.start() - 48):match.start()]
        relative = _RELATIVE_RE.match(comparison_text, match.end()) or _RELATIVE_RE.search(match[0])
        if _AMOUNT_PREFIX_RE.search(preceding) and not relative and bound not in amount_leaves:
            problems.append(f"the amount comparison must use {bound[0].value} with {value}")

    for (op, value), count in (text_bounds - numeric_leaves).items():
        problems.append(f"the text requires {count} more {op.value} comparison(s) with {value}")

    operators = Counter(leaf.op for leaf in leaves)
    operators[Operator.IS_MISSING] += sum(operator == "is_missing" for _, operator, _ in feature_filters)
    operators[Operator.EQ] += sum(operator in {"is_false", "is_true"} for _, operator, _ in feature_filters)
    for op, pattern in _OPERATOR_PHRASES.items():
        if len(pattern.findall(comparison_text)) > operators[op]:
            problems.append(f"the text contains a {op.value} comparison missing from the rule")
    groups = _groups(rule.when)
    for group, pattern in _GROUP_PHRASES.items():
        if len(pattern.findall(comparison_text)) > groups[group]:
            problems.append(f"the text names a {group.__name__} group missing from the rule")
    problems.extend(_group_structure_problems(comparison_text, rule.when, groups))
    if include_advisory:
        problems.extend(_structure_advice(plain, rule, leaves))
    return problems


def _children_of(condition: Condition, kind: type) -> list[Condition]:
    found: list[Condition] = []
    match condition:
        case NotOf(child):
            if kind is NotOf:
                found.append(child)
            found.extend(_children_of(child, kind))
        case AllOf(children) | AnyOf(children):
            if isinstance(condition, kind):
                found.append(condition)
            for child in children:
                found.extend(_children_of(child, kind))
    return found


def _bool_count(leaves: list[Leaf], value: bool) -> int:
    count = 0
    for leaf in leaves:
        values = _leaf_values(leaf)
        if leaf.op in (Operator.EQ, Operator.IN) and any(v is value for v in values):
            count += 1
        elif leaf.op in (Operator.NEQ, Operator.NOT_IN) and any(v is (not value) for v in values):
            count += 1
    return count


def _group_structure_problems(text: str, condition: Condition, groups: Counter[type]) -> list[str]:
    problems: list[str] = []
    nots = _NOT_RE.findall(text)
    if groups[NotOf] > len(nots):
        problems.append("the rule negates something the text never says \"it is not the case that\" about")
    negated = Counter(type(child) for child in _children_of(condition, NotOf))
    expected = Counter()
    for match in _NOT_SCOPE_RE.finditer(text):
        if match["all"]:
            expected[AllOf] += 1
        elif match["any"]:
            expected[AnyOf] += 1
    for kind, count in expected.items():
        if negated[kind] < count:
            problems.append(f"\"it is not the case that\" must cover the whole {kind.__name__} group the text names")
    if not _ANY_EVIDENCE.search(_BOUND_OR_RE.sub(" ", text)) and any(
        len(group.children) > 1 for group in _children_of(condition, AnyOf)
    ):
        problems.append("the rule has an any group but the text never says either/or or any one of")
    for (parent, child), phrase in _NESTED_GROUPS.items():
        if phrase.search(text) and not any(
            isinstance(item, child) for group in _children_of(condition, parent) for item in group.children
        ):
            problems.append(f"the text names a {child.__name__} inside a {parent.__name__} group")
    for phrase, kind, name in ((_EMPTY_ALL_RE, AllOf, "all"), (_EMPTY_ANY_RE, AnyOf, "any")):
        explicit = len(phrase.findall(text))
        actual = sum(1 for g in _children_of(condition, kind) if not g.children)
        if explicit != actual:
            problems.append(f"the rule needs exactly {explicit} empty {name} group(s)")
    return problems


def _structure_advice(text: str, rule: CompiledRule, leaves: list[Leaf]) -> list[str]:
    problems: list[str] = []
    any_groups = _children_of(rule.when, AnyOf)
    all_groups = _children_of(rule.when, AllOf)
    if any(len(g.children) == 1 for g in (*any_groups, *all_groups)) and not re.search(r"\bof these\b", text, re.I):
        problems.append("a group holds a single condition; a condition from the text may be missing")
    literal = re.sub(r"\bwhich is (?:always|never) true\b", " ", text, flags=re.I)
    literal = re.sub(
        r"\b(?:things|conditions|these|following|them|those|both|all)\b[^.:;]{0,24}?\btrue\b", " ", literal, flags=re.I
    )
    filters = Counter(
        spec.filter[1] for leaf in leaves
        if (spec := FEATURES.get(leaf.fact)) is not None and spec.filter is not None
    )
    for word, value in (("true", True), ("false", False)):
        stated = _bool_count(leaves, value) + filters["is_true" if value else "is_false"]
        if len(re.findall(rf"\b{word}\b", literal, re.I)) > stated:
            problems.append(f"the text compares with {word}, which the rule does not")
    facts = {leaf.fact for leaf in leaves}
    for fact in facts:
        evidence = _FACT_EVIDENCE.get(fact)
        if evidence is not None and not evidence.search(text):
            problems.append(f"{fact} is not described by the text")
    for pattern, allowed in _TEXT_DEMANDS:
        if pattern.search(text) and not facts & allowed:
            problems.append(f"the text describes one of {', '.join(sorted(allowed))}, which the rule does not use")
    values = {v for leaf in leaves for v in _leaf_values(leaf) if isinstance(v, str)}
    for pattern, value in _ENUM_WORDS:
        if pattern.search(text) and value not in values:
            problems.append(f"the text names {value}, which the rule does not use")
    for leaf in leaves:
        domain = _ENUM_DOMAINS.get(leaf.fact)
        if domain is None:
            continue
        for value in _leaf_values(leaf):
            if isinstance(value, str) and value in _ENUM_VALUES and value not in domain:
                problems.append(f"{value!r} is not a value of {leaf.fact}")
    for leaf in leaves:
        if leaf.fact == "counterparty.confirmed_fraud" and leaf.op is Operator.EQ and leaf.value is False:
            if re.search(r"\bconfirm", text, re.I) and not _NEGATED_RE.search(text):
                problems.append("the text says the payee is confirmed, so confirmed_fraud must be true")
    new_payee_facts = {"counterparty.is_new", "counterparty.first_seen_days", "event.counterparty.first_seen"}
    if "f.out_sum_90m" in facts and not facts & new_payee_facts and re.search(
        r"\b(?:never (?:been )?paid|new payees?|first (?:paid|payment))\b", text, re.I
    ):
        problems.append("the text limits the sum to new payees, which is f.out_new_sum_90m")
    return problems


def check_rule(text: str, rule: CompiledRule, *, include_advisory: bool = True) -> list[str]:
    problems: list[str] = []
    leaves = list(iter_leaves(rule.when))
    plain = strip_quoted(text)
    quotes = quoted_strings(text)
    typed_literal = re.search(r"\bthe (?:number|string|boolean)\b|\b(?:true|false|null)\b", plain, re.I)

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
        if include_advisory and leaf.op in (Operator.EQ, Operator.NEQ, Operator.IN, Operator.NOT_IN):
            for value in _leaf_values(leaf):
                kind = "bool" if isinstance(value, bool) else "int" if type(value) is int else "str" if isinstance(value, str) else "null"
                if kind != expected and typed_literal is None:
                    problems.append(
                        f"{leaf.fact} holds {expected} but the value {json.dumps(value)} is {kind}, and the text "
                        "does not name a different type"
                    )

    text_numbers = set(numbers_in(plain))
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
                if leaf.fact == "event.customer.age_band" and value in _ENUM_VALUES:
                    accounted.update(int(number) for number in re.findall(r"\d+", value))
                else:
                    accounted.update(numbers_in(value))
    accounted |= rule_ints

    for number in rule_ints:
        if number not in text_numbers and str(number) not in quotes:
            problems.append(f"the number {number} is in the rule but not in the text")
    if include_advisory:
        for number in text_numbers - accounted:
            problems.append(f"the number {number} in the text is not used by any value or keyword window")

    for value in rule_strings:
        if value not in quotes and value not in _ENUM_VALUES:
            problems.append(f"the string {json.dumps(value)} is neither quoted in the text nor a published enum value")
    missing_quotes = Counter(quotes) - Counter(rule_strings) if include_advisory else set(quotes) - set(rule_strings)
    for quote in missing_quotes:
        problems.append(f"the quoted text {json.dumps(quote)} must appear exactly as a string value")

    problems.extend(_check_fact_bindings(text, plain, leaves, include_advisory=include_advisory))
    problems.extend(_check_condition_words(plain, rule, leaves, include_advisory=include_advisory))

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


def canonical(condition: Condition) -> Any:
    match condition:
        case Leaf(fact, op, value):
            if isinstance(value, list):
                return ["leaf", fact, op.value, sorted({json.dumps(element) for element in value})]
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


def _sanitize(condition: Condition) -> Condition:
    match condition:
        case Leaf(fact, op, value):
            if fact in ALL_KEYWORDS or _UNDEFINED_RE.fullmatch(fact):
                return condition
            name = re.sub(r"[^a-z0-9_]+", "_", fact.lower()).strip("_")[:64] or "unknown"
            return Leaf(f"{UNDEFINED_PREFIX}{name}", op, value)
        case AllOf(children):
            return AllOf(tuple(_sanitize(child) for child in children))
        case AnyOf(children):
            return AnyOf(tuple(_sanitize(child) for child in children))
        case NotOf(child):
            return NotOf(_sanitize(child))
    raise TypeError(condition)


def sanitize_facts(rule: CompiledRule) -> CompiledRule:
    return CompiledRule(id=rule.id, when=_sanitize(rule.when), then=rule.then, stop=rule.stop)
