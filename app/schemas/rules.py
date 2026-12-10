from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final, TypeAlias

from app.schemas.enums import (
    LIST_OPERATORS,
    NUMERIC_OPERATORS,
    RULE_DECISIONS,
    RULE_REASONS,
    Decision,
    Operator,
    ReasonCode,
)

Scalar: TypeAlias = int | str | bool | None
LeafValue: TypeAlias = Scalar | list[Scalar]


class RuleShapeError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RuleText:
    id: str
    priority: int
    enabled: bool
    text: str

    @property
    def order_key(self) -> tuple[int, str]:
        return (self.priority, self.id)


@dataclass(frozen=True, slots=True)
class Ruleset:
    version: str
    default_decision: Decision
    default_reason: ReasonCode
    rules: tuple[RuleText, ...]

    @classmethod
    def from_json(cls, obj: Mapping[str, Any]) -> Ruleset:
        return cls(
            version=obj["version"],
            default_decision=Decision(obj["default"]["decision"]),
            default_reason=ReasonCode(obj["default"]["reason"]),
            rules=tuple(
                RuleText(id=r["id"], priority=r["priority"], enabled=r["enabled"], text=r["text"])
                for r in obj["rules"]
            ),
        )

    def evaluation_order(self) -> list[RuleText]:
        return sorted((r for r in self.rules if r.enabled), key=lambda r: r.order_key)


@dataclass(frozen=True, slots=True)
class Leaf:
    fact: str
    op: Operator
    value: LeafValue


@dataclass(frozen=True, slots=True)
class AllOf:
    children: tuple[Condition, ...]


@dataclass(frozen=True, slots=True)
class AnyOf:
    children: tuple[Condition, ...]


@dataclass(frozen=True, slots=True)
class NotOf:
    child: Condition


Condition: TypeAlias = Leaf | AllOf | AnyOf | NotOf


@dataclass(frozen=True, slots=True)
class Outcome:
    decision: Decision
    reason: ReasonCode
    freeze: bool = False


@dataclass(frozen=True, slots=True)
class CompiledRule:
    id: str
    when: Condition
    then: Outcome
    stop: bool

    def facts_read(self) -> list[str]:
        return list(dict.fromkeys(leaf.fact for leaf in iter_leaves(self.when)))


@dataclass(frozen=True, slots=True)
class CompiledRuleset:
    version: str
    default_decision: Decision
    default_reason: ReasonCode
    rules: tuple[CompiledRule, ...]

    def facts_read(self) -> list[str]:
        return list(dict.fromkeys(fact for rule in self.rules for fact in rule.facts_read()))


def iter_leaves(condition: Condition) -> Iterator[Leaf]:
    match condition:
        case Leaf():
            yield condition
        case AllOf(children) | AnyOf(children):
            for child in children:
                yield from iter_leaves(child)
        case NotOf(child):
            yield from iter_leaves(child)


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, bool | str) or type(value) is int


def _parse_value(op: Operator, value: Any, path: str) -> LeafValue:
    if op is Operator.IS_MISSING:
        return None
    if op in NUMERIC_OPERATORS:
        if type(value) is not int:
            raise RuleShapeError(f"{path}: {op} needs an integer value")
        return value
    if op in LIST_OPERATORS:
        if not isinstance(value, list) or not all(_is_scalar(v) for v in value):
            raise RuleShapeError(f"{path}: {op} needs an array of scalars")
        return list(value)
    if op is Operator.CONTAINS_ANY:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise RuleShapeError(f"{path}: contains_any needs an array of strings")
        return list(value)
    if not _is_scalar(value):
        raise RuleShapeError(f"{path}: {op} needs a scalar value")
    return value


def parse_condition(obj: Any, path: str = "when", depth: int = 0) -> Condition:
    if depth > 32:
        raise RuleShapeError(f"{path}: nested too deeply")
    if not isinstance(obj, Mapping):
        raise RuleShapeError(f"{path}: condition must be an object")
    keys = set(obj)
    if keys == {"all"} or keys == {"any"}:
        name = "all" if "all" in obj else "any"
        items = obj[name]
        if not isinstance(items, list):
            raise RuleShapeError(f"{path}.{name}: must be an array")
        children = tuple(parse_condition(c, f"{path}.{name}[{i}]", depth + 1) for i, c in enumerate(items))
        return AllOf(children) if name == "all" else AnyOf(children)
    if keys == {"not"}:
        return NotOf(parse_condition(obj["not"], f"{path}.not", depth + 1))
    if "fact" in obj and "op" in obj and keys <= {"fact", "op", "value"}:
        fact = obj["fact"]
        if not isinstance(fact, str) or not fact:
            raise RuleShapeError(f"{path}.fact: must be a non-empty string")
        try:
            op = Operator(obj["op"])
        except ValueError:
            raise RuleShapeError(f"{path}.op: unknown operator {obj['op']!r}") from None
        if op is not Operator.IS_MISSING and "value" not in obj:
            raise RuleShapeError(f"{path}.value: required for {op}")
        return Leaf(fact=fact, op=op, value=_parse_value(op, obj.get("value"), f"{path}.value"))
    raise RuleShapeError(f"{path}: not a condition: keys {sorted(keys)}")


def parse_outcome(obj: Any, path: str = "then") -> Outcome:
    if not isinstance(obj, Mapping):
        raise RuleShapeError(f"{path}: must be an object")
    decision = obj.get("decision")
    reason = obj.get("reason")
    freeze = obj.get("freeze", False)
    if decision not in RULE_DECISIONS:
        raise RuleShapeError(f"{path}.decision: {decision!r}")
    if reason not in RULE_REASONS:
        raise RuleShapeError(f"{path}.reason: {reason!r}")
    if not isinstance(freeze, bool):
        raise RuleShapeError(f"{path}.freeze: must be a boolean")
    if freeze and decision != Decision.DECLINE:
        raise RuleShapeError(f"{path}.freeze: only on DECLINE rules")
    return Outcome(decision=Decision(decision), reason=ReasonCode(reason), freeze=freeze)


def parse_compiled_rule(obj: Any, expected_id: str | None = None) -> CompiledRule:
    if not isinstance(obj, Mapping):
        raise RuleShapeError("rule must be an object")
    rule_id = obj.get("id", expected_id)
    if not isinstance(rule_id, str) or (expected_id is not None and rule_id != expected_id):
        raise RuleShapeError(f"id: expected {expected_id!r}, got {rule_id!r}")
    stop = obj.get("stop")
    if not isinstance(stop, bool):
        raise RuleShapeError("stop: must be a boolean")
    return CompiledRule(
        id=rule_id,
        when=parse_condition(obj.get("when")),
        then=parse_outcome(obj.get("then")),
        stop=stop,
    )


def condition_to_json(condition: Condition) -> dict[str, Any]:
    match condition:
        case Leaf(fact, op, value):
            return {"fact": fact, "op": op.value, "value": value}
        case AllOf(children):
            return {"all": [condition_to_json(c) for c in children]}
        case AnyOf(children):
            return {"any": [condition_to_json(c) for c in children]}
        case NotOf(child):
            return {"not": condition_to_json(child)}
    raise TypeError(condition)


def compiled_rule_to_json(rule: CompiledRule) -> dict[str, Any]:
    return {
        "id": rule.id,
        "when": condition_to_json(rule.when),
        "then": {
            "decision": rule.then.decision.value,
            "reason": rule.then.reason.value,
            "freeze": rule.then.freeze,
        },
        "stop": rule.stop,
    }


_SCALAR_SCHEMA: Final[dict[str, Any]] = {"type": ["integer", "string", "boolean", "null"]}

COMPILED_RULE_JSON_SCHEMA: Final[dict[str, Any]] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "CompiledRule",
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "when", "then", "stop"],
    "properties": {
        "id": {"type": "string"},
        "when": {"$ref": "#/$defs/condition"},
        "then": {
            "type": "object",
            "additionalProperties": False,
            "required": ["decision", "reason", "freeze"],
            "properties": {
                "decision": {"enum": sorted(d.value for d in RULE_DECISIONS)},
                "reason": {"enum": sorted(r.value for r in RULE_REASONS)},
                "freeze": {"type": "boolean"},
            },
        },
        "stop": {"type": "boolean"},
    },
    "$defs": {
        "condition": {
            "anyOf": [
                {"$ref": "#/$defs/leaf"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["all"],
                    "properties": {"all": {"type": "array", "items": {"$ref": "#/$defs/condition"}}},
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["any"],
                    "properties": {"any": {"type": "array", "items": {"$ref": "#/$defs/condition"}}},
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["not"],
                    "properties": {"not": {"$ref": "#/$defs/condition"}},
                },
            ]
        },
        "leaf": {
            "type": "object",
            "additionalProperties": False,
            "required": ["fact", "op", "value"],
            "properties": {
                "fact": {"type": "string"},
                "op": {"enum": [o.value for o in Operator]},
                "value": {"anyOf": [_SCALAR_SCHEMA, {"type": "array", "items": _SCALAR_SCHEMA}]},
            },
        },
    },
}
