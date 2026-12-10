import asyncio
import json
from types import SimpleNamespace

import pytest

from app.repositories.rule_cache import InMemoryRuleCache
from app.schemas.rules import Ruleset, parse_compiled_rule
from app.services.compiler.guards import check_rule
from app.services.compiler.llm import OpenAIRuleTranslator
from app.services.compiler.service import CompilationFailed, RuleCompilerService
from app.services.rule_engine import evaluate


OUTCOME = "hold it as mule activity and keep checking the rest."
AMOUNT_AND_AGE_OF_PAYEE = (
    f"If both the amount is 15000 Taka or more and the payee was first paid 15000 days ago or more, {OUTCOME}"
)
AMOUNT_AND_DAYS = {
    "all": [
        {"fact": "event.amount", "op": "gte", "value": 15000},
        {"fact": "counterparty.first_seen_days", "op": "gte", "value": 15000},
    ],
}


def translation(when):
    return {
        "when": when,
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }


def ruleset(text):
    return Ruleset.from_json(
        {
            "version": "R",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R1", "priority": 0, "enabled": True, "text": text}],
        }
    )


@pytest.mark.parametrize(
    "when",
    [
        {"fact": "event.amount", "op": "gte", "value": 15000},
        {
            "all": [
                {"fact": "event.amount", "op": "gt", "value": 15000},
                AMOUNT_AND_DAYS["all"][1],
            ],
        },
        {
            "all": [
                {"fact": "undefined.amount", "op": "gte", "value": 15000},
                AMOUNT_AND_DAYS["all"][1],
            ],
        },
    ],
)
def test_guards_require_each_bound_and_the_explicit_amount_fact(when):
    assert check_rule(AMOUNT_AND_AGE_OF_PAYEE, parse_compiled_rule(translation(AMOUNT_AND_DAYS), "R1")) == []
    assert check_rule(AMOUNT_AND_AGE_OF_PAYEE, parse_compiled_rule(translation(when), "R1"))


@pytest.mark.parametrize(("phrase", "age_band"), [("46 to 59", "46-59"), ("60 or more", "60+")])
def test_guards_accept_spoken_age_bands(phrase, age_band):
    text = f"If the customer is aged {phrase}, {OUTCOME}"
    correct = {"fact": "event.customer.age_band", "op": "eq", "value": age_band}
    assert check_rule(text, parse_compiled_rule(translation(correct), "R1")) == []


def test_guards_preserve_typed_negation_and_literal_lists():
    clause = "whether the payee is new equals the number 1"
    text = f"If it is not the case that {clause}, {OUTCOME}"
    unequal_types = {"fact": "counterparty.is_new", "op": "eq", "value": 1}
    negated = parse_compiled_rule(translation({"not": unequal_types}), "R1")
    assert check_rule(text, negated) == []
    assert evaluate(negated.when, lambda _: True) is True
    assert check_rule(text, parse_compiled_rule(translation(unequal_types), "R1"))

    text = f'If the memo contains any of these, ignoring case: "a b", "a  b", "a b", {OUTCOME}'
    good = {"fact": "event.memo", "op": "contains_any", "value": ["a b", "a  b", "a b"]}
    assert check_rule(text, parse_compiled_rule(translation(good), "R1")) == []
    for values in [["a b", "a  b"], ["a  b", "a b", "a b"]]:
        assert check_rule(text, parse_compiled_rule(translation({**good, "value": values}), "R1"))


def test_guards_keep_missing_facts_distinct_from_inequality():
    missing = {"fact": "event.memo", "op": "is_missing", "value": None}
    text = f"If the memo is missing or null, {OUTCOME}"
    assert check_rule(text, parse_compiled_rule(translation(missing), "R1")) == []
    wrong = {**missing, "op": "neq"}
    assert check_rule(text, parse_compiled_rule(translation(wrong), "R1"))


@pytest.mark.parametrize(
    ("phrase", "leaf", "actual"),
    [
        ("the memo is more than the number 7", {"fact": "event.memo", "op": "gt", "value": 7}, "8"),
        (
            'the amount contains any of these, ignoring case: the string "5"',
            {"fact": "event.amount", "op": "contains_any", "value": ["5"]},
            5,
        ),
        (
            'the amount is none of these: 15000 and the string "5"',
            {"fact": "event.amount", "op": "not_in", "value": [15000, "5"]},
            15000,
        ),
    ],
)
def test_guards_allow_deliberate_type_mismatches(phrase, leaf, actual):
    parsed = parse_compiled_rule(translation(leaf), "R1")
    assert check_rule(f"If {phrase}, {OUTCOME}", parsed) == []
    assert evaluate(parsed.when, lambda _: actual) is False


@pytest.mark.parametrize(
    ("condition", "leaf"),
    [
        (
            "there were at least 2 earlier transfers or MFS cash-outs of the same device with an amount"
            " of at least 10000 Taka in the 60 minutes before this event",
            {"fact": "f.dev_big_60m", "op": "gte", "value": 2},
        ),
        (
            "the sum of amounts in earlier transfers of the same account in the 90 minutes"
            " before this event whose payee's first payment date is missing or null is at least 20000 Taka",
            {"fact": "f.out_new_sum_90m", "op": "gte", "value": 20000},
        ),
        (
            "there were at least 2 logins where success equals false from the same device in the 30 minutes"
            " before this event",
            {"fact": "f.dev_fail_30m", "op": "gte", "value": 2},
        ),
    ],
)
def test_feature_filters_account_for_condition_words(condition, leaf):
    text = f"If {condition}, {OUTCOME}"
    assert check_rule(text, parse_compiled_rule(translation(leaf), "R1")) == []


@pytest.mark.parametrize(
    ("connector", "group", "wrong_group"), [("both", "all", "any"), ("either", "any", "all")]
)
def test_guards_reject_swapping_explicit_groups(connector, group, wrong_group):
    conjunction = "and" if connector == "both" else "or"
    text = (
        f"If {connector} the amount is 15000 Taka or more {conjunction} the payee was first paid "
        f"15000 days ago or more, {OUTCOME}"
    )
    conditions = AMOUNT_AND_DAYS["all"]
    assert check_rule(text, parse_compiled_rule(translation({group: conditions}), "R1")) == []
    assert check_rule(text, parse_compiled_rule(translation({wrong_group: conditions}), "R1"))


def test_invalid_translations_are_never_published_or_applied():
    class Translator:
        async def translate(self, *_):
            return translation(AMOUNT_AND_DAYS["all"][0])

    async def run():
        source = ruleset(AMOUNT_AND_AGE_OF_PAYEE)
        compiler = RuleCompilerService(Translator(), InMemoryRuleCache("test"))
        with pytest.raises(CompilationFailed):
            await compiler.compile(source)
        assert compiler.provisional(source) is None

    asyncio.run(run())


def test_completed_samples_are_available_while_another_sample_is_waiting():
    class Translator:
        def __init__(self):
            self.calls = 0
            self.third_started = asyncio.Event()
            self.release = asyncio.Event()

        async def translate(self, *_):
            self.calls += 1
            if self.calls == 3:
                self.third_started.set()
                await self.release.wait()
            return translation(AMOUNT_AND_DAYS)

    async def run():
        translator = Translator()
        source = ruleset(AMOUNT_AND_AGE_OF_PAYEE)
        compiler = RuleCompilerService(translator, InMemoryRuleCache("test"))
        task = asyncio.create_task(compiler.compile(source))
        try:
            await asyncio.wait_for(translator.third_started.wait(), 1)
            for _ in range(10):
                if compiler.provisional(source) is not None:
                    break
                await asyncio.sleep(0)
            assert compiler.provisional(source) is not None
            assert not task.done()
        finally:
            translator.release.set()
            await task

    asyncio.run(run())


def test_a_valid_draft_survives_the_rule_deadline():
    class Translator:
        def __init__(self):
            self.calls = 0
            self.block = asyncio.Event()

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 1:
                await self.block.wait()
            return translation(AMOUNT_AND_DAYS)

    async def run():
        source = ruleset(AMOUNT_AND_AGE_OF_PAYEE)
        compiler = RuleCompilerService(Translator(), InMemoryRuleCache("test"), rule_deadline_seconds=0.05)
        compiled = await asyncio.wait_for(compiler.compile(source), 1)
        assert compiled.rules[0] == parse_compiled_rule(translation(AMOUNT_AND_DAYS), "R1")

    asyncio.run(run())


def test_rule_cache_preserves_whitespace_inside_literals():
    spaced = f'If the memo is equal to "a  b", {OUTCOME}'
    unspaced = f'If the memo is equal to "a b", {OUTCOME}'
    cache = InMemoryRuleCache("test")
    compiled = translation({"fact": "event.memo", "op": "eq", "value": "a  b"})
    cache.put(spaced, compiled)
    assert cache.get(unspaced) is None
    assert cache.get(spaced) == compiled


def test_long_quoted_rule_reaches_the_translator():
    literal = "a" * 6001
    text = f'If the memo is equal to "{literal}", {OUTCOME}'
    result = translation({"fact": "event.memo", "op": "eq", "value": literal})

    class Responses:
        async def create(self, **kwargs):
            assert literal in kwargs["input"]
            return SimpleNamespace(status="completed", output_text=json.dumps({"rule": result}))

    client = SimpleNamespace(responses=Responses())
    translator = OpenAIRuleTranslator(client, "unused", "medium", 1)
    assert asyncio.run(translator.translate(text)) == result
