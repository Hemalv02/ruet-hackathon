from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from app.schemas.enums import OUTGOING_PAYMENT_TYPES, EventType, Operator
from app.schemas.keywords import FEATURES, FeatureSpec
from app.schemas.rules import Leaf, Scalar


BOUNDARIES: Final = {
    "at least": Operator.GTE,
    "no more than": Operator.LTE,
    "more than": Operator.GT,
    "less than": Operator.LT,
    "or more": Operator.GTE,
    "or less": Operator.LTE,
}
BOUND_RE: Final = re.compile(
    r"\b(?P<prefix>no more than|at least|more than|less than)\s+(?:the number\s+)?(?P<right>-?\d+)\b"
    r"|(?<![\w\-.])(?P<left>-?\d+)\b"
    r"(?:\s*(?:%|(?:taka|percent|per cent|minutes?|hours?|days?|seconds?|ago)\b))*"
    r"\s+(?P<suffix>or more|or less)\b",
    re.I,
)

QUOTED_TEXT: Final = r'"(?:[^"\\]|\\.)*"|“[^”]*”'
_TEXT_FACTS: Final = {
    "the merchant category": "event.merchant.category",
    "the merchant's category": "event.merchant.category",
    "the category of the merchant": "event.merchant.category",
    "the merchant country": "event.merchant.country",
    "the merchant's country": "event.merchant.country",
    "the country of the merchant": "event.merchant.country",
    "the biller category": "event.biller_category",
    "the biller's category": "event.biller_category",
    "the memo": "event.memo",
    "the payee's name": "event.counterparty.name",
    "the payee's bank": "event.counterparty.bank",
    "the reset method": "event.method",
    "the password reset method": "event.method",
    "the customer's home city": "event.customer.home_geo",
}
_TEXT_OPERATORS: Final = {
    "is equal to": Operator.EQ,
    "equals": Operator.EQ,
    "is not equal to": Operator.NEQ,
    "is something other than": Operator.NEQ,
}
_LIST_OPERATORS: Final = {
    "is one of": Operator.IN,
    "is none of": Operator.NOT_IN,
    "contains any of these, ignoring case": Operator.CONTAINS_ANY,
}
_FIELD_NAMES = "|".join(re.escape(name).replace("'", "['’]") for name in _TEXT_FACTS)
_SCALAR = rf"(?:(?:the string\s+)?(?:{QUOTED_TEXT})|(?:the number\s+)?-?[0-9]+\b|(?:true|false|null)\b)"
_SCALAR_RE = re.compile(_SCALAR, re.I)
_LIST = rf"{_SCALAR}(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_SCALAR})*"
_TEXT_COMPARISON = (
    rf"\b(?P<field>{_FIELD_NAMES})\s+(?:"
    rf"(?P<missing>is missing or null)\b|(?P<operator>{'|'.join(_TEXT_OPERATORS)})\s+(?P<scalar>{_SCALAR})"
    rf"|(?P<list_operator>{'|'.join(_LIST_OPERATORS)})(?:\s+these)?"
    rf"(?:\s*:\s*|\s+)(?:(?P<empty>an empty list of values(?:, which is (?:never|always) true)?)|(?P<values>{_LIST})))"
)
_TEXT_CLAUSE = re.compile(_TEXT_COMPARISON, re.I)
_TEXT_OR_QUOTE = re.compile(rf"{_TEXT_COMPARISON}|{QUOTED_TEXT}", re.I)

_FEATURE_EVENTS: Final = {
    "card payment": frozenset({EventType.CARD_TXN}),
    "bill payment": frozenset({EventType.BILL_PAY}),
    "mfs cash-out": frozenset({EventType.MFS_CASHOUT}),
    "transfer": frozenset({EventType.TRANSFER}),
    "outgoing payment": OUTGOING_PAYMENT_TYPES,
}
_FEATURE_KEYS: Final = {
    "card": "card_id", "account": "account_id", "customer": "customer.id", "device": "device_id",
}
_FEATURE_MEASURES: Final = {
    "number": "count", "count": "count", "sum of amounts": "sum", "total amount": "sum",
    "largest amount": "max", "maximum amount": "max",
}
_EVENT_NAME = (
    r"(?P<family>card payment|bill payment|mfs cash-out|transfer|outgoing payment)s?"
    r"(?:\s*\((?:a )?transfers?, mfs cash-outs?, card payments? or bill payments?\))?"
)
_CURRENT_EVENT = r"(?:this (?:one|event|payment|transaction|transfer)|the current (?:event|payment|transaction|transfer))\b"
_WINDOW = rf"\s+in (?:the )?(?P<window>[0-9]+) minutes? before {_CURRENT_EVENT}"
_CURRENT_INCLUSION = (
    rf"(?P<includes>(?:(?:also\s+)?counting|including|plus|together with|along with) "
    rf"{_CURRENT_EVENT}(?:\s+(?:too|as well))?(?:\s+if it qualifies)?|"
    rf"{_CURRENT_EVENT} (?:also counts|counts too|is (?:also )?(?:included|counted)|included|too|as well)\b)"
)
_INCLUDING_CURRENT = rf"(?:\s*,?\s*(?:and\s+)?{_CURRENT_INCLUSION})?"
_FEATURE_END = (
    rf"(?!\s*,?\s*(?:whose|that|with|where|excluding|except|counting|including|{_CURRENT_EVENT})\b)"
    r"(?=\s*(?:[,.;:)]|$)|\s+(?:is|are|and|or|then)\b)"
)
_DESCRIBED_FEATURE_RE = re.compile(
    rf"\b(?:the )?(?P<measure>{'|'.join(_FEATURE_MEASURES)}) (?:of|among|over|across) (?:the )?"
    rf"(?:earlier|prior|previous) {_EVENT_NAME} (?:from|of|on|by) the same "
    rf"(?P<key>{'|'.join(_FEATURE_KEYS)}){_WINDOW}{_INCLUDING_CURRENT}"
    + _FEATURE_END,
    re.I,
)
_SPOKEN_COUNT_RE = re.compile(
    rf"\b(?:this|the same|the) (?P<key>{'|'.join(_FEATURE_KEYS)}) (?:has |had )?already "
    rf"(?:made|sent) (?P<bound>(?:(?:no more than|at least|more than|less than) [0-9]+|"
    rf"[0-9]+ or (?:more|less))) {_EVENT_NAME}{_WINDOW}{_INCLUDING_CURRENT}"
    + _FEATURE_END,
    re.I,
)
_PAYER_COUNT = (
    r"(?:number|count) of (?:(?:different|distinct) (?:sending |sender )?accounts?\b"
    r"|(?:different|distinct) (?:values of (?:the )?)?(?:sending |sender )?account (?:ids?|identifiers)\b)"
)
_PAYER_HISTORY_RE = re.compile(
    rf"\b(?:the )?(?:{_PAYER_COUNT} (?:that (?:sent|made) (?:earlier |prior |previous )?transfers? to"
    rf"|(?:among|of|in) (?:the )?(?:earlier |prior |previous )?transfers? (?:to|of))"
    rf"|(?:number|count) of (?:different|distinct) (?:payers|senders) (?:that (?:sent|made) )?"
    rf"(?:earlier |prior |previous )?transfers? to"
    rf"|how many (?:different|distinct) (?:source|sending|sender) accounts? (?:sent|made) "
    rf"(?:earlier |prior |previous )?transfers? to) the same (?:payee|recipient) account"
    rf"{_WINDOW}(?:\s*\(both ends of the window included\))?"
    rf"(?:\s*,?\s*(?:and\s+)?(?P<parenthesized>\()?(?:{_CURRENT_INCLUSION}"
    rf"|(?P<excludes>(?:not counting|not including|excluding|without counting)\s+{_CURRENT_EVENT}"
    rf"|{_CURRENT_EVENT} (?:does not count|is (?:not (?:included|counted)|excluded))\b))"
    rf"(?(parenthesized)\)))?"
    rf"(?:\s*,(?=\s+is\b))?{_FEATURE_END}",
    re.I,
)


def _describable_history_feature(spec: FeatureSpec) -> bool:
    return spec.filter is None and (
        spec.kind in _FEATURE_MEASURES.values()
        or (spec.kind == "distinct" and spec.key == "counterparty.account_id" and spec.value_path == "account_id")
    )


_FEATURE_BY_DESCRIPTION: Final = {
    (spec.kind, spec.types, spec.key, spec.window_min, spec.include_current): spec.name
    for spec in FEATURES.values()
    if _describable_history_feature(spec)
}
_FEATURE_BY_WINDOW: Final[dict[tuple[object, ...], tuple[str, ...]]] = {}
for _description, _name in _FEATURE_BY_DESCRIPTION.items():
    _window_key = _description[:4]
    _FEATURE_BY_WINDOW[_window_key] = (*_FEATURE_BY_WINDOW.get(_window_key, ()), _name)


def _feature_for(key: tuple[object, ...], stated: bool) -> str | None:
    if (exact := _FEATURE_BY_DESCRIPTION.get(key)) is not None:
        return exact
    if stated:
        return None
    candidates = _FEATURE_BY_WINDOW.get(key[:4], ())
    return candidates[0] if len(candidates) == 1 else None


_FIRST_PAID = re.compile(r"\b(?:the payee was first paid|the customer first paid (?:this|the) payee)\s+", re.I)
_AMOUNT = re.compile(
    r"\b(?:the (?:(?:current|requested|transaction|payment) )?amount|"
    r"this (?:event|payment|transfer)['’]s amount|its amount|the (?:available )?account balance)\s+is\s+",
    re.I,
)


@dataclass(frozen=True, slots=True)
class HistoryBinding:
    fact: str | None
    minutes: int
    operator: Operator | None
    value: int | None


def _scalar(text: str) -> Scalar:
    untyped = re.sub(r"^the (?:string|number)\s+", "", text, flags=re.I)
    if untyped.startswith(('"', "“")):
        return untyped[1:-1]
    if untyped.lower() in {"true", "false", "null"}:
        return {"true": True, "false": False, "null": None}[untyped.lower()]
    return int(untyped)


def _text_leaf(match: re.Match[str]) -> Leaf | None:
    field = match["field"].lower().replace("’", "'")
    fact = _TEXT_FACTS[field]
    if match["missing"]:
        return Leaf(fact, Operator.IS_MISSING, None)
    # The PDF does not define escape sequences inside quoted rule literals.
    if scalar := match["scalar"]:
        if "\\" in scalar:
            return None
        return Leaf(fact, _TEXT_OPERATORS[match["operator"].lower()], _scalar(scalar))
    operator = _LIST_OPERATORS[match["list_operator"].lower()]
    raw_values = match["values"] or ""
    if "\\" in raw_values:
        return None
    values = [_scalar(item[0]) for item in _SCALAR_RE.finditer(raw_values)]
    if operator is Operator.CONTAINS_ANY and not all(isinstance(value, str) for value in values):
        return None
    return Leaf(fact, operator, values)


def text_clause(text: str) -> Leaf | None:
    match = _TEXT_CLAUSE.fullmatch(text.strip())
    return _text_leaf(match) if match else None


def text_bindings(text: str) -> Iterator[Leaf]:
    for match in _TEXT_OR_QUOTE.finditer(text):
        if match["field"] is not None and (leaf := _text_leaf(match)) is not None:
            if leaf.fact == "event.customer.home_geo" and re.search(
                r"\b(?:matches|equals)\s+$", text[max(0, match.start() - 30):match.start()], re.I,
            ):
                continue
            yield leaf


def _amount_leaf(prefix: re.Match[str], bound: re.Match[str]) -> Leaf:
    fact = "account.balance" if "account balance" in prefix[0].lower() else "event.amount"
    operator = BOUNDARIES[(bound["prefix"] or bound["suffix"]).lower()]
    return Leaf(fact, operator, int(bound["right"] or bound["left"]))


def amount_clause(text: str) -> Leaf | None:
    if (prefix := _AMOUNT.match(text)) is None:
        return None
    bound = BOUND_RE.match(text, prefix.end())
    if bound is None or not re.fullmatch(r"(?:\s+taka)?", text[bound.end():], re.I):
        return None
    return _amount_leaf(prefix, bound)


def balance_bindings(text: str) -> Iterator[Leaf]:
    for prefix in _AMOUNT.finditer(text):
        if "account balance" in prefix[0].lower() and (bound := BOUND_RE.match(text, prefix.end())):
            yield _amount_leaf(prefix, bound)


def _history_binding(text: str, match: re.Match[str]) -> tuple[HistoryBinding, int]:
    groups = match.groupdict()
    minutes = int(groups["window"])
    includes = groups["includes"] is not None
    if match.re is _PAYER_HISTORY_RE:
        key = ("distinct", _FEATURE_EVENTS["transfer"], "counterparty.account_id", minutes, includes)
    else:
        key = (
            _FEATURE_MEASURES[groups["measure"]] if "measure" in groups else "count",
            _FEATURE_EVENTS[groups["family"]],
            _FEATURE_KEYS[groups["key"]],
            minutes,
            includes,
        )
    end = match.end()
    if spoken_bound := groups.get("bound"):
        bound = BOUND_RE.fullmatch(spoken_bound)
    else:
        suffix = re.match(r"\s+is\s+", text[end:])
        bound = BOUND_RE.match(text, end + suffix.end()) if suffix else None
        if bound is not None:
            end = bound.end()
    operator = BOUNDARIES[bound["prefix"] or bound["suffix"]] if bound else None
    value = int(bound["right"] or bound["left"]) if bound else None
    return HistoryBinding(_feature_for(key, includes or groups.get("excludes") is not None), minutes, operator, value), end


def history_bindings(text: str) -> Iterator[HistoryBinding]:
    normalized = " ".join(text.lower().split())
    for pattern in (_DESCRIBED_FEATURE_RE, _SPOKEN_COUNT_RE, _PAYER_HISTORY_RE):
        for match in pattern.finditer(normalized):
            binding, _ = _history_binding(normalized, match)
            yield binding


def history_clause(text: str) -> Leaf | None:
    normalized = " ".join(text.lower().split())
    for pattern in (_DESCRIBED_FEATURE_RE, _SPOKEN_COUNT_RE, _PAYER_HISTORY_RE):
        match = pattern.match(normalized)
        if match is None:
            continue
        binding, end = _history_binding(normalized, match)
        if binding.operator is not None and re.fullmatch(r"(?:\s+taka)?", normalized[end:]):
            return Leaf(binding.fact or f"undefined.history_{binding.minutes}m", binding.operator, binding.value)
    return None


def first_paid_bindings(text: str) -> Iterator[Leaf]:
    for match in _FIRST_PAID.finditer(text):
        bound = BOUND_RE.match(text, match.end())
        if bound is None:
            continue
        if bound["prefix"]:
            unit = re.match(r"\s+days? ago\b", text[bound.end():], re.I)
        else:
            unit = re.search(r"\bdays? ago\b", bound[0], re.I)
        if unit is not None:
            operator = BOUNDARIES[(bound["prefix"] or bound["suffix"]).lower()]
            yield Leaf("counterparty.first_seen_days", operator, int(bound["right"] or bound["left"]))
