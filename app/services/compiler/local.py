from __future__ import annotations

import re
from itertools import islice
from typing import Final

from app.schemas.enums import Decision, Operator, ReasonCode
from app.schemas.keywords import FEATURES
from app.schemas.rules import AllOf, AnyOf, CompiledRule, Condition, Leaf, NotOf, Outcome, RuleText
from app.services.compiler.bindings import BOUNDARIES, BOUND_RE, QUOTED_TEXT, amount_clause, history_clause, text_clause
from app.services.compiler.desk import desk_clause


_REASON_WORDS: Final = {
    "account takeover": ReasonCode.ACCOUNT_TAKEOVER,
    "mule activity": ReasonCode.MULE_ACTIVITY,
    "social engineering scam": ReasonCode.SOCIAL_ENGINEERING_SCAM,
    "card testing": ReasonCode.CARD_TESTING,
    "dormant reactivation": ReasonCode.DORMANT_REACTIVATION,
}
_CONDITION = rf"(?:{QUOTED_TEXT}|[^\x22“])+?"
_ACTION = (
    r"(?P<decision>approve|hold|decline)\s+it(?:\s+(?P<analysts>for the analysts))?\s+"
    rf"(?:with no fraud reason|as\s+(?:an?\s+)?(?P<reason>{'|'.join(_REASON_WORDS)}))"
    r"(?P<freeze>\s*(?:,\s*(?:and\s+)?|\s+and\s+)freeze the account)?"
)
_TERMINATION = r"(?P<termination>keep checking the rest|don['’]t check any further rules)"
_IF_RULE = re.compile(
    rf"(?:if|when)\s+(?P<condition>{_CONDITION})(?:\s*,\s*(?:then\s+)?|\s+then\s+){_ACTION}"
    rf"\s*,?\s*and\s+{_TERMINATION}\s*[.!]?",
    re.I,
)
_OUTCOME_FIRST_RULE = re.compile(
    rf"{_ACTION}\s+when\s+(?P<condition>{_CONDITION})\.\s+(?:once that matches,\s+)?{_TERMINATION}\s*[.!]?",
    re.I,
)
_CONDITION_LAST_RULE = re.compile(
    rf"{_ACTION},\s*and\s+{_TERMINATION},\s*if\s+(?P<condition>{_CONDITION})\s*[.!]",
    re.I,
)
_NEGATION = re.compile(r"it is not the case that\s+", re.I)
_GROUP = re.compile(r"(?:(?P<both>both)|(?P<either>either))\s+", re.I)
_LIST_GROUP = re.compile(r"(?:(?P<all>all)|any one) of these(?: conditions)?(?: holds?)?\s*:\s*", re.I)
_LIST_LABEL = re.compile(r"^(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth),\s*", re.I)
_LIST_SIZES: Final = {
    word: index for index, word in enumerate(
        ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"), start=2,
    )
}
_COUNTED_GROUP = re.compile(
    rf"(?P<size>{'|'.join(_LIST_SIZES)}) things(?: are all true| come together)?\s*:\s*", re.I,
)
_EMPTY_GROUP = re.compile(
    r"(?:(?P<all>all)|any) of an empty list of conditions"
    r"(?: (?:are|is) (?:met|true))?(?:, which is (?P<truth>always|never) true)?", re.I,
)
_TOKEN = re.compile(
    rf"{QUOTED_TEXT}|(?P<open>\()|(?P<close>\))|(?P<separator>,\s*and\b|\band\b|\bor\b|[;,])", re.I,
)
_SPACE_OR_QUOTE = re.compile(rf"{QUOTED_TEXT}|\s+")
_ALSO = re.compile(r"^on top of both of those\s+", re.I)
_SIM_SWAP = re.compile(
    r"(?:(?:the customer['’]s|their) SIM was swapped|the customer['’]s latest SIM swap was)\s+", re.I,
)
_DHAKA_HOUR = re.compile(r"the hour on (?:a|the) (?:24-hour )?Dhaka clock is\s+", re.I)
_NEW_PAYEE = re.compile(
    r"(?:it is|it['’]s) a transfer to a payee (?:they|this customer) (?:have|has) never paid before", re.I,
)
_FAILED_LOGINS = re.compile(
    r"the customer has failed to log in (?P<count>[0-9]+) or (?P<bound>more|less) times"
    r" in the (?P<window>[0-9]+) minutes? before this (?:one|event)", re.I,
)


def _leaf(clause: str) -> Leaf | None:
    if leaf := desk_clause(clause) or text_clause(clause) or amount_clause(clause) or history_clause(clause):
        return leaf
    if _NEW_PAYEE.fullmatch(clause):
        return Leaf("counterparty.is_new", Operator.EQ, True)
    if failed := _FAILED_LOGINS.fullmatch(clause):
        window = int(failed["window"])
        fact = "f.failed_25m" if window == 25 else f"f.failed_logins_{window}m"
        operator = BOUNDARIES["or " + failed["bound"].lower()]
        return Leaf(fact if fact in FEATURES else f"undefined.failed_logins_{window}m", operator, int(failed["count"]))
    for pattern, fact, units in (
        (_SIM_SWAP, "f.mins_since_sim_swap", r"\s+minutes? ago"),
        (_DHAKA_HOUR, "txn.hour", ""),
    ):
        prefix = pattern.match(clause)
        if prefix is None:
            continue
        bound = BOUND_RE.match(clause, prefix.end())
        if bound is None:
            continue
        number = bound["right"] or bound["left"]
        if bound["prefix"]:
            unit_text = clause[bound.end():]
        else:
            if bound.end() != len(clause):
                continue
            unit_text = bound[0][len(number):-len(bound["suffix"])].rstrip()
        if re.fullmatch(units, unit_text, re.I):
            operator = BOUNDARIES[(bound["prefix"] or bound["suffix"]).lower()]
            return Leaf(fact, operator, int(number))
    return None


def _parts(clause: str, start: int, ends: list[re.Match[str]]) -> list[str]:
    starts = [start, *(match.end() for match in ends)]
    stops = [*(match.start() for match in ends), len(clause)]
    return [clause[left:right].strip() for left, right in zip(starts, stops, strict=True)]


def _children(clauses: list[str], depth: int) -> tuple[Condition, ...] | None:
    children: list[Condition] = []
    for clause in clauses:
        child = _condition(clause, depth + 1)
        if child is None:
            return None
        children.append(child)
    return tuple(children)


def _top_tokens(clause: str, start: int = 0):
    level = 0
    for token in _TOKEN.finditer(clause, start):
        if token["open"]:
            level += 1
        elif token["close"]:
            level -= 1
            if level < 0:
                return
        if level == 0:
            yield token


def _condition(clause: str, depth: int = 0, *, allow_implicit_all: bool = True) -> Condition | None:
    if depth > 5:
        return None
    clause = clause.strip()
    while clause.startswith("(") and clause.endswith(")"):
        closing = next(_top_tokens(clause), None)
        if closing is None or closing.end() != len(clause):
            break
        clause = clause[1:-1].strip()
    if leaf := _leaf(clause):
        return leaf
    if negation := _NEGATION.match(clause):
        child = _condition(clause[negation.end():], depth + 1, allow_implicit_all=False)
        if child is not None:
            return NotOf(child)
    if empty := _EMPTY_GROUP.fullmatch(clause):
        if empty["truth"] and (empty["truth"].lower() == "always") != bool(empty["all"]):
            return None
        return AllOf(()) if empty["all"] else AnyOf(())
    if group := _COUNTED_GROUP.match(clause) or _LIST_GROUP.match(clause):
        count = group.groupdict().get("size")
        ends = [
            match for match in _top_tokens(clause, group.end())
            if (match["separator"] or "")[:1] in {",", ";"}
        ]
        semicolons = [match for match in ends if match["separator"] == ";"]
        if semicolons or count is None:
            ends = semicolons
        if count is not None and len(ends) + 1 != _LIST_SIZES[count.lower()]:
            return None
        if ends:
            children = _children([_LIST_LABEL.sub("", item) for item in _parts(clause, group.end(), ends)], depth)
            if children is not None:
                return AllOf(children) if count or group["all"] else AnyOf(children)
        return None
    if group := _GROUP.match(clause):
        connector = "and" if group["both"] else "or"
        matches = (
            match for match in _top_tokens(clause, group.end())
            if (match["separator"] or "").lower().endswith(connector)
        )
        splits = list(islice(matches, 9))
        if len(splits) > 8:
            return None
        result = None
        for split in splits:
            left = _condition(clause[group.end():split.start()], depth + 1, allow_implicit_all=False)
            if left is None:
                continue
            right = _condition(clause[split.end():], depth + 1, allow_implicit_all=False)
            if right is not None:
                if result is not None:
                    return None
                result = AllOf((left, right)) if group["both"] else AnyOf((left, right))
        return result
    if not allow_implicit_all:
        return None
    ends = [
        match for match in _top_tokens(clause)
        if (match["separator"] or "").startswith(",") and match["separator"] != ","
    ]
    if ends:
        clauses = [_ALSO.sub("", part) for part in _parts(clause, 0, ends)]
        if children := _children(clauses, depth):
            return AllOf(children)
    return None


def compile_local(rule: RuleText) -> CompiledRule | None:
    text = _SPACE_OR_QUOTE.sub(lambda match: " " if match[0].isspace() else match[0], rule.text.strip())
    match = _IF_RULE.fullmatch(text) or _OUTCOME_FIRST_RULE.fullmatch(text) or _CONDITION_LAST_RULE.fullmatch(text)
    if match is None:
        return None
    condition = _condition(match["condition"])
    if condition is None:
        return None
    decision = Decision(match["decision"].upper())
    freeze = bool(match["freeze"])
    if (freeze and decision is not Decision.DECLINE) or (match["analysts"] and decision is not Decision.HOLD):
        return None
    reason_text = match["reason"]
    reason = _REASON_WORDS[reason_text.lower()] if reason_text else ReasonCode.NONE
    stop = match["termination"].lower().startswith("don")
    return CompiledRule(rule.id, condition, Outcome(decision, reason, freeze), stop)
