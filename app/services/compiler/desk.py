from __future__ import annotations

import json
import re
from typing import Final

from app.schemas.enums import Operator
from app.schemas.rules import Leaf, Scalar
from app.services.compiler.bindings import QUOTED_TEXT
from app.services.compiler.desk_vocabulary import ENUM_WORDS, FACT_NAMES


_FACT = re.compile(
    r"(?P<fact>" + "|".join(re.escape(name).replace("'", "['’]") for name in sorted(FACT_NAMES, key=len, reverse=True))
    + r")\s+",
    re.I,
)
_OPERATORS: Final = {
    "contains any of these, ignoring case": Operator.CONTAINS_ANY,
    "is something other than": Operator.NEQ,
    "is not equal to": Operator.NEQ,
    "is equal to": Operator.EQ,
    "is no more than": Operator.LTE,
    "is at least": Operator.GTE,
    "is more than": Operator.GT,
    "is less than": Operator.LT,
    "is none of": Operator.NOT_IN,
    "is one of": Operator.IN,
    "equals": Operator.EQ,
    "is": Operator.EQ,
}
_COMPARISON = re.compile(r"(?P<op>" + "|".join(_OPERATORS) + r")(?:\s*:\s*|\s+)(?P<value>.+)", re.I)
_BOUND_SUFFIX = re.compile(r"(?P<number>.+) or (?P<bound>more|less)", re.I)
_NUMBER = re.compile(r"(?:the number )?(-?[0-9]+)(?:\s+(?:taka|minutes?|days?|percent|per cent|%))?", re.I)
_BOOLEAN = re.compile(r"(?:the boolean )?(true|false)", re.I)
_STRING = re.compile(rf"(?:the string )?(?P<literal>{QUOTED_TEXT})", re.I)
_EMPTY_LIST = re.compile(r"an empty list of values(?:, which is (?:never|always) true(?: when present)?)?", re.I)
_EMPTY_CONTAINS = re.compile(r"contains any of an empty list of strings(?:, ignoring case)?(?:, which is never true)?", re.I)
_LIST_SEPARATOR = re.compile(rf"{QUOTED_TEXT}|(?P<split>,\s*(?:(?:and|or)\s+)?|\s+or\s+(?!more\b|older\b|less\b)|\s+and\s+)", re.I)
_IMPLIED_ENUM: Final = (
    (re.compile(r"this event is\s+", re.I), ("event.type",)),
    (re.compile(r"the transfer is sent by\s+", re.I), ("event.rail",)),
    (re.compile(r"the customer is\s+(?:an?\s+)?", re.I), ("event.customer.age_band", "event.customer.segment")),
    (re.compile(r"the card payment is made\s+(?:at a\s+)?", re.I), ("event.entry_mode",)),
)
_HOME_LOCATION = re.compile(
    r"(?:the city where this event was made|the event location) is (?P<outside>not )?"
    r"the customer['’]s (?:usual )?home city",
    re.I,
)
_BAD_VALUE: Final = object()
_NUMERIC_OPERATORS: Final = {Operator.GT, Operator.GTE, Operator.LT, Operator.LTE}
_LIST_OPERATORS: Final = {Operator.IN, Operator.NOT_IN, Operator.CONTAINS_ANY}


def _value(text: str, fact: str) -> Scalar | object:
    if literal := _STRING.fullmatch(text):
        quoted = literal["literal"]
        if quoted.startswith('"'):
            try:
                return json.loads(quoted)
            except ValueError:
                pass
        return quoted[1:-1]
    if number := _NUMBER.fullmatch(text):
        try:
            return int(number[1])
        except ValueError:
            return _BAD_VALUE
    if boolean := _BOOLEAN.fullmatch(text):
        return boolean[1].lower() == "true"
    if text.lower() == "null":
        return None
    return ENUM_WORDS.get(fact, {}).get(text.lower(), _BAD_VALUE)


def _values(text: str, fact: str) -> list[Scalar] | None:
    text = re.sub(r"^(?:these\s*:\s*|these\s+|:\s*)", "", text, flags=re.I)
    if _EMPTY_LIST.fullmatch(text):
        return []
    values = []
    start = 0
    for split in (*_LIST_SEPARATOR.finditer(text), None):
        if split is not None and split["split"] is None:
            continue
        end = len(text) if split is None else split.start()
        value = _value(text[start:end].strip(), fact)
        if value is _BAD_VALUE:
            return None
        values.append(value)
        if split is not None:
            start = split.end()
    return values


def desk_clause(clause: str) -> Leaf | None:
    if location := _HOME_LOCATION.fullmatch(clause):
        return Leaf("txn.geo_is_home", Operator.EQ, location["outside"] is None)
    for pattern, facts in _IMPLIED_ENUM:
        if prefix := pattern.match(clause):
            value = clause[prefix.end():].lower().removesuffix(" customer")
            for fact in facts:
                if enum := ENUM_WORDS[fact].get(value):
                    return Leaf(fact, Operator.EQ, enum)

    subject = _FACT.match(clause)
    if subject is None:
        return None
    fact = FACT_NAMES[subject["fact"].lower().replace("’", "'")]
    comparison = clause[subject.end():]
    if comparison.lower() == "is missing or null":
        return Leaf(fact, Operator.IS_MISSING, None)
    if _EMPTY_CONTAINS.fullmatch(comparison):
        return Leaf(fact, Operator.CONTAINS_ANY, [])

    parsed = _COMPARISON.fullmatch(comparison)
    if parsed is None:
        return None
    op = _OPERATORS[parsed["op"].lower()]
    raw = parsed["value"]
    if op in _LIST_OPERATORS:
        values = _values(raw, fact)
        if values is not None and (op is not Operator.CONTAINS_ANY or all(isinstance(v, str) for v in values)):
            return Leaf(fact, op, values)
        return None
    if parsed["op"].lower() == "is" and (bound := _BOUND_SUFFIX.fullmatch(raw)):
        value = _value(bound["number"], fact)
        if type(value) is int:
            return Leaf(fact, Operator.GTE if bound["bound"].lower() == "more" else Operator.LTE, value)
    value = _value(raw, fact)
    if value is _BAD_VALUE or (op in _NUMERIC_OPERATORS and type(value) is not int):
        return None
    return Leaf(fact, op, value)
