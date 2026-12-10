from __future__ import annotations

import re
from typing import Final

from app.schemas.enums import Decision, ReasonCode
from app.schemas.rules import CompiledRule, NotOf, Outcome, RuleText
from app.services.compiler.bindings import QUOTED_TEXT, amount_clause, history_clause, text_clause


_REASON_WORDS: Final = {
    "account takeover": ReasonCode.ACCOUNT_TAKEOVER,
    "mule activity": ReasonCode.MULE_ACTIVITY,
    "social engineering scam": ReasonCode.SOCIAL_ENGINEERING_SCAM,
    "card testing": ReasonCode.CARD_TESTING,
    "dormant reactivation": ReasonCode.DORMANT_REACTIVATION,
}
_CONDITION = rf"(?:{QUOTED_TEXT}|[^\x22“])+?"
_OUTCOME = (
    r"(?P<decision>approve|hold|decline)\s+it(?:\s+(?P<analysts>for the analysts))?\s+"
    rf"(?:with no fraud reason|as\s+(?:an?\s+)?(?P<reason>{'|'.join(_REASON_WORDS)}))"
    r"(?P<freeze>\s*(?:,\s*(?:and\s+)?|\s+and\s+)freeze the account)?"
    r"\s*,?\s*and\s+(?P<termination>keep checking the rest|don['’]t check any further rules)"
)
_IF_RULE = re.compile(
    rf"if\s+(?P<condition>{_CONDITION})(?:\s*,\s*(?:then\s+)?|\s+then\s+){_OUTCOME}\s*[.!]?",
    re.I,
)
_NEGATION = re.compile(r"it is not the case that\s+", re.I)


def compile_local(rule: RuleText) -> CompiledRule | None:
    match = _IF_RULE.fullmatch(rule.text.strip())
    if match is None:
        return None
    clause = match["condition"].strip()
    negation = _NEGATION.match(clause)
    if negation:
        clause = clause[negation.end():]
    leaf = text_clause(clause) or amount_clause(clause) or history_clause(clause)
    if leaf is None:
        return None
    decision = Decision(match["decision"].upper())
    freeze = bool(match["freeze"])
    if (freeze and decision is not Decision.DECLINE) or (match["analysts"] and decision is not Decision.HOLD):
        return None
    reason_text = match["reason"]
    reason = _REASON_WORDS[reason_text.lower()] if reason_text else ReasonCode.NONE
    stop = match["termination"].lower().startswith("don")
    condition = NotOf(leaf) if negation else leaf
    return CompiledRule(rule.id, condition, Outcome(decision, reason, freeze), stop)
