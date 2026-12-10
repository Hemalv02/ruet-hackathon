import asyncio
import json
from decimal import Decimal
from threading import get_ident
from types import SimpleNamespace

import pytest

from app.repositories.rule_cache import FileRuleCache, InMemoryRuleCache
from app.repositories.sessions import InMemorySessionRepository
from app.schemas.rules import Ruleset, parse_compiled_rule
from app.services.bank import BankService
from app.services.compiler.anthropic import AnthropicRuleTranslator, unpack_rule
from app.services.compiler.budget import BudgetLimit, OpenAIRequestBudget
from app.services.compiler.guards import check_rule
from app.services.compiler.llm import OpenAIRuleTranslator, TranslationError
from app.services.compiler.service import CompilationFailed, RuleCompilerService
from app.services.decide import DecideService
from app.services.facts import FactService
from app.services.rule_engine import RuleEngine, evaluate
from app.services.validation import EventValidator
from tests.test_contract import EVENTS
from tests.test_sequencing_regressions import event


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
    deduplicated = parse_compiled_rule(translation({**good, "value": ["a b", "a  b"]}), "R1")
    assert check_rule(text, deduplicated)
    assert check_rule(text, deduplicated, include_advisory=False) == []
    reordered = parse_compiled_rule(translation({**good, "value": ["a  b", "a b", "a b"]}), "R1")
    assert check_rule(text, reordered) == []
    assert evaluate(reordered.when, lambda _: "a  B")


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
    ("condition", "fact", "incorrect_fact", "threshold"),
    [
        (
            "the same card has already made 3 or more card payments in the 30 minutes before this one",
            "f.card_30m", "f.out_count_30m", 3,
        ),
        (
            "the count of earlier card payments on the same card in the 30 minutes before this event is at least 30",
            "f.card_30m", "f.card_count_10m", 30,
        ),
        (
            "the largest amount among earlier card payments of the same card in the 30 minutes before this one"
            " is at least 5000 Taka",
            "f.card_max_30m", "f.card_30m", 5000,
        ),
        (
            "the sum of amounts over earlier outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"
            " from the same account in the 30 minutes before this one, including this event is at least 5000 Taka",
            "f.out_sum_30m_inc", "f.out_sum_30m", 5000,
        ),
    ],
)
def test_explicit_history_descriptions_bind_to_the_published_feature(condition, fact, incorrect_fact, threshold):
    text = f"If {condition}, {OUTCOME}"
    leaf = {"op": "gte", "value": threshold}
    correct = parse_compiled_rule(translation({**leaf, "fact": fact}), "R1")
    incorrect = parse_compiled_rule(translation({**leaf, "fact": incorrect_fact}), "R1")
    assert check_rule(text, correct) == []
    assert check_rule(text, incorrect, include_advisory=False)


def test_filtered_history_description_is_not_treated_as_an_unfiltered_count():
    text = (
        "If the number of earlier card payments of the same card in the 10 minutes before this event"
        f" whose amount is 100 Taka or less is at least 3, {OUTCOME}"
    )
    leaf = {"fact": "f.small_card_10m", "op": "gte", "value": 3}
    assert check_rule(text, parse_compiled_rule(translation(leaf), "R1")) == []


def test_unanimous_wrong_history_binding_cannot_become_a_fallback_or_cache_hit():
    text = (
        "Hold it as mule activity if the same card has already made 3 or more card payments "
        "in the 30 minutes before this one. Keep checking the rest."
    )
    wrong = translation({"fact": "f.out_count_30m", "op": "gte", "value": 3})

    class Translator:
        async def translate(self, *_):
            return wrong

    async def run():
        cache = InMemoryRuleCache("test")
        cache.put(text, wrong)
        compiler = RuleCompilerService(Translator(), cache)
        source = ruleset(text)
        assert compiler.provisional(source) is None
        with pytest.raises(CompilationFailed):
            await compiler.compile(source)
        assert compiler.provisional(source) is None
        assert compiler._available(source.rules[0]) is None

    asyncio.run(run())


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


def test_fallback_preserves_truly_undefined_facts_without_caching_repairs():
    text = f"If both the amount is 15000 Taka or more and the payee risk score is at least 15000, {OUTCOME}"

    class Translator:
        async def translate(self, *_):
            return {
                "when": {
                    "all": [
                        {"fact": "event.amount", "op": "gte", "value": 15000},
                        {"fact": "payee.risk_score", "op": "gte", "value": 15000},
                    ],
                },
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
                "stop": True,
            }

    async def run():
        source = ruleset(text)
        cache = InMemoryRuleCache("test")
        compiler = RuleCompilerService(Translator(), cache)
        compiled = await compiler.compile(source)
        rule = compiled.rules[0]
        assert rule.id == "R1"
        assert [leaf.fact for leaf in rule.when.children] == ["event.amount", "undefined.payee_risk_score"]
        assert (rule.then.decision.value, rule.then.reason.value, rule.then.freeze, rule.stop) == (
            "HOLD",
            "MULE_ACTIVITY",
            False,
            False,
        )
        assert cache.get(text) is None
        assert compiler._provisional.get(text) is None
        assert compiler.provisional(source) is not None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("condition", "correct", "wrong"),
    [
        (
            'the merchant category is equal to "GROCERY"',
            {"fact": "event.merchant.category", "op": "eq", "value": "GROCERY"},
            {"fact": "event.merchant.country", "op": "eq", "value": "GROCERY"},
        ),
        (
            'the merchant’s country is none of these: "BD", "MY"',
            {"fact": "event.merchant.country", "op": "not_in", "value": ["BD", "MY"]},
            {"fact": "event.merchant.category", "op": "not_in", "value": ["BD", "MY"]},
        ),
        (
            "the number of earlier card payments on the same card in the 35 minutes before this event is at least 1",
            {"fact": "undefined.history_35m", "op": "gte", "value": 1},
            {"fact": "f.card_30m", "op": "gte", "value": 1},
        ),
    ],
)
def test_known_clauses_compile_locally_and_bad_model_bindings_fail_even_in_fallback(condition, correct, wrong):
    text = f"If {condition}, {OUTCOME}"
    model_only = f"Hold it as mule activity if {condition}. Keep checking the rest."
    incorrect = parse_compiled_rule(translation(wrong), "R1")
    assert check_rule(text, incorrect)
    assert check_rule(model_only, incorrect)

    class Translator:
        calls = 0

        async def translate(self, *_):
            self.calls += 1
            return translation(wrong)

    async def run():
        translator = Translator()
        cache = InMemoryRuleCache("test")
        cache.put(text, translation(wrong))
        cache.put(model_only, translation(wrong))
        compiler = RuleCompilerService(translator, cache)
        compiled = await compiler.compile(ruleset(text))
        assert compiled.rules == (parse_compiled_rule(translation(correct), "R1"),)
        assert translator.calls == 0
        with pytest.raises(CompilationFailed):
            await compiler.compile(ruleset(model_only))
        assert compiler.provisional(ruleset(model_only)) is None
        assert compiler._available(ruleset(model_only).rules[0]) is None
        assert translator.calls > 0

    asyncio.run(run())


def test_recognized_payee_age_cannot_be_sanitized_into_an_undefined_fact():
    incorrect_age = {"fact": "undefined.payee_age_days", "op": "gte", "value": 15000}
    wrong = {"all": [AMOUNT_AND_DAYS["all"][0], incorrect_age]}
    assert check_rule(AMOUNT_AND_AGE_OF_PAYEE, parse_compiled_rule(translation(wrong), "R1"), include_advisory=False)


def test_local_rules_preserve_quoted_punctuation_and_freeze_stop_outcomes():
    text = 'If the memo contains any of these, ignoring case: "a, then decline it", " বাংলা ", ' \
        "then decline it as card testing, freeze the account, and don’t check any further rules."
    expected = {
        "when": {"fact": "event.memo", "op": "contains_any", "value": ["a, then decline it", " বাংলা "]},
        "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
        "stop": True,
    }

    async def run():
        compiler = RuleCompilerService(None, InMemoryRuleCache("test"))
        compiled = await compiler.compile(ruleset(text))
        assert compiled.rules == (parse_compiled_rule(expected, "R1"),)

    asyncio.run(run())


def test_concurrent_cold_nights_compile_exact_rules_without_provider_slots():
    class Translator:
        calls = 0

        async def translate(self, *_):
            self.calls += 1
            await asyncio.sleep(4)
            raise AssertionError("locally recognized rule was sent to the provider")

    async def run():
        translator = Translator()
        compiler = RuleCompilerService(translator, InMemoryRuleCache("test"), max_concurrency=1, max_pending_rules=1)
        service = DecideService(InMemorySessionRepository(), EventValidator(), BankService(FactService(), RuleEngine()), compiler)

        async def night(number):
            session = f"audit-night-{number}"
            category = f"CATEGORY-{number}-0"
            config = {
                **EVENTS[1]["config"],
                "rules": {
                    "version": "fresh",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {"id": f"R-{row}", "priority": row, "enabled": True,
                         "text": f'If the merchant category is equal to "CATEGORY-{number}-{row}", {OUTCOME}'}
                        for row in range(5)
                    ],
                },
            }
            assert (await service.handle(event(1, "SESSION_START", session_id=session, config=config)))[0] == 200
            merchant = {"id": "M1", "category": category, "country": "BD"}
            status, body = await service.handle(event(2, "CARD_TXN", session_id=session, merchant=merchant))
            assert (status, body["decision"], body["matched_rules"]) == (200, "HOLD", ["R-0"])

        try:
            await asyncio.wait_for(asyncio.gather(*(night(number) for number in range(6))), 2)
            assert translator.calls == 0
        finally:
            await service.close()
            await compiler.close()

    asyncio.run(run())


def test_batches_model_only_cold_rules_and_retries_a_bad_binding_individually():
    class Translator:
        def __init__(self):
            self.batches = []
            self.singles = []

        @staticmethod
        def compile(text):
            return translation({"fact": "event.merchant.category", "op": "eq", "value": text.split('"')[1]})

        async def translate_batch(self, texts, *_):
            self.batches.append(texts)
            await asyncio.sleep(0.03)
            candidates = [self.compile(text) for text in texts]
            if '"CATEGORY-0-0"' in texts[0]:
                candidates[0]["when"]["fact"] = "event.merchant.country"
            return tuple(candidates)

        async def translate(self, text, *_):
            self.singles.append(text)
            await asyncio.sleep(0.03)
            return self.compile(text)

    async def run():
        translator = Translator()
        compiler = RuleCompilerService(translator, InMemoryRuleCache("test"), max_concurrency=6)
        service = DecideService(
            InMemorySessionRepository(), EventValidator(), BankService(FactService(), RuleEngine()), compiler,
            compile_wait_seconds=0.35, response_deadline_seconds=0.8,
        )

        async def night(number):
            session = f"batch-night-{number}"
            category = f"CATEGORY-{number}-0"
            config = {
                **EVENTS[1]["config"],
                "rules": {
                    "version": "fresh",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {"id": f"R-{row}", "priority": row, "enabled": True, "text":
                         f'Hold it as mule activity if the merchant category is equal to "CATEGORY-{number}-{row}".'
                         " Keep checking the rest."}
                        for row in range(5)
                    ],
                },
            }
            assert (await service.handle(event(1, "SESSION_START", session_id=session, config=config)))[0] == 200
            merchant = {"id": "M1", "category": category, "country": "BD"}
            status, body = await service.handle(event(2, "CARD_TXN", session_id=session, merchant=merchant))
            assert (status, body["decision"], body["matched_rules"]) == (200, "HOLD", ["R-0"])

        try:
            await asyncio.gather(*(night(number) for number in range(6)))
            assert len(translator.batches) == 18
            assert all(len(batch) == 5 for batch in translator.batches)
            assert len(translator.singles) == 2
            assert all('"CATEGORY-0-0"' in text for text in translator.singles)
        finally:
            await service.close()
            await compiler.close()

    asyncio.run(run())


@pytest.mark.parametrize("complete", [True, False])
def test_batch_deadline_only_activates_a_complete_set_of_checked_rules(complete):
    class Translator:
        def __init__(self):
            self.calls = 0
            self.release = asyncio.Event()

        async def translate_batch(self, texts, *_):
            self.calls += 1
            first = self.calls == 1
            if not first:
                await self.release.wait()
            replies = [
                translation({"fact": "event.merchant.category", "op": "eq", "value": text.split('"')[1]})
                for text in texts
            ]
            if first and not complete:
                replies[-1]["when"]["fact"] = "event.merchant.country"
            return tuple(replies)

        async def translate(self, *_):
            raise AssertionError("the other batch samples are still pending")

    async def run():
        translator = Translator()
        compiler = RuleCompilerService(translator, InMemoryRuleCache("test"))
        service = DecideService(
            InMemorySessionRepository(), EventValidator(), BankService(FactService(), RuleEngine()), compiler,
            compile_wait_seconds=0.12, response_deadline_seconds=0.5,
        )
        config = {**EVENTS[1]["config"], "rules": dict(EVENTS[1]["config"]["rules"])}
        config["rules"]["rules"] = [
            {"id": f"R-{idx}", "priority": idx, "enabled": True,
             "text": f'Hold it as mule activity if the merchant category is equal to "{category}". Keep checking the rest.'}
            for idx, category in enumerate(("GROCERY", "BOOKS", "TRAVEL"))
        ]
        payload = event(1, "SESSION_START", config=config)
        try:
            reply = await service.handle(payload)
            if complete:
                assert reply[0] == 200
            else:
                assert reply == (422, {"error": "COMPILATION_FAILED"})
            before = await service.handle(event(2, "CARD_TXN"))
            assert before[1]["decision"] == ("HOLD" if complete else "APPROVE")
            translator.release.set()
            await asyncio.sleep(0.02)
            assert await service.handle(payload) == reply
            after = await service.handle(event(3, "CARD_TXN"))
            assert after[1]["decision"] == before[1]["decision"]
        finally:
            translator.release.set()
            await service.close()
            await compiler.close()

    asyncio.run(run())


@pytest.mark.parametrize("duplicate_index", [False, True])
def test_openai_batch_uses_input_indexes_and_rejects_ambiguous_mapping(duplicate_index):
    first = translation({"fact": "event.amount", "op": "gte", "value": 1})
    second = translation({"fact": "event.amount", "op": "gte", "value": 2})

    class Responses:
        async def create(self, **kwargs):
            assert kwargs["text"]["format"]["name"] == "compiled_rules"
            instructions, message = kwargs["input"]
            assert instructions["role"] == "developer"
            assert message["role"] == "user"
            assert "instructions" not in kwargs
            data = json.loads(message["content"].split("\n", 1)[1])
            assert data == [{"index": 0, "text": "first"}, {"index": 1, "text": "second"}]
            rows = [{"index": 1, "rule": second}, {"index": int(duplicate_index), "rule": first}]
            return SimpleNamespace(status="completed", output_text=json.dumps({"rules": rows}))

    async def run():
        translator = OpenAIRuleTranslator(SimpleNamespace(responses=Responses()), "unused", "medium", 1)
        if duplicate_index:
            with pytest.raises(TranslationError, match="duplicate"):
                await translator.translate_batch(("first", "second"), "medium", None)
        else:
            assert await translator.translate_batch(("first", "second"), "medium", None) == (first, second)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("condition", "leaf"),
    [
        ("this payment’s amount is 15000 Taka or more", {"fact": "event.amount", "op": "gt", "value": 15000}),
        ("this payment’s amount is 15000 Taka or more", {"fact": "event.amount", "op": "gte", "value": 15001}),
        ("the SIM swap was 60 minutes ago or less", {"fact": "f.mins_since_sim_swap", "op": "lt", "value": 60}),
    ],
)
def test_clear_boundary_conflicts_never_become_drafts_or_live_rules(condition, leaf):
    class Translator:
        def __init__(self):
            self.calls = 0
            self.other_sample_started = asyncio.Event()
            self.release = asyncio.Event()

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 1:
                self.other_sample_started.set()
                await self.release.wait()
            return translation(leaf)

    async def run():
        source = ruleset(f"Hold it as mule activity if {condition}. Keep checking the rest.")
        cache = InMemoryRuleCache("test")
        translator = Translator()
        compiler = RuleCompilerService(translator, cache, fast_samples=2, strong_samples=1, max_strong_calls=1)
        task = asyncio.create_task(compiler.compile(source))
        try:
            await asyncio.wait_for(translator.other_sample_started.wait(), 1)
            for _ in range(10):
                await asyncio.sleep(0)
            assert compiler._provisional.get(source.rules[0].text) is None
        finally:
            translator.release.set()
            with pytest.raises(CompilationFailed):
                await task
        assert cache.get(source.rules[0].text) is None

    asyncio.run(run())


def test_compile_fails_when_no_translation_parses():
    class Translator:
        async def translate(self, *_):
            return {"when": {"fact": "event.amount"}, "then": {}, "stop": False}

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


def test_pending_translation_limit_shares_existing_work_and_recovers():
    first = "Hold it as mule activity if the amount is at least 1 Taka. Keep checking the rest."
    second = "Hold it as mule activity if the amount is at least 2 Taka. Keep checking the rest."

    class Translator:
        def __init__(self):
            self.calls = []
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def translate(self, text, *_):
            self.calls.append(text)
            self.started.set()
            await self.release.wait()
            return translation({"fact": "event.amount", "op": "gte", "value": 1 if text == first else 2})

    async def run():
        translator = Translator()
        compiler = RuleCompilerService(
            translator, InMemoryRuleCache("test"), fast_samples=1, max_pending_rules=1,
        )
        compiler.prewarm(ruleset(first))
        await asyncio.wait_for(translator.started.wait(), 1)
        compiler.prewarm(ruleset(second))
        with pytest.raises(CompilationFailed, match="queue is full"):
            await compiler.compile(ruleset(second))
        duplicate = asyncio.create_task(compiler.compile(ruleset(first)))
        translator.release.set()
        assert (await duplicate).rules[0].when.value == 1
        assert (await compiler.compile(ruleset(second))).rules[0].when.value == 2
        assert translator.calls == [first, second]

    asyncio.run(run())


def test_file_cache_ignores_malformed_records_and_persists_off_the_event_loop(tmp_path):
    path = tmp_path / "cache.jsonl"
    good = translation({"fact": "event.amount", "op": "gte", "value": 3})
    records = InMemoryRuleCache("test")
    path.write_bytes(
        b"\xff\n"
        + json.dumps({"key": records.key("text"), "text": "text", "rule": good}).encode()
        + b"\n"
        + json.dumps({"key": records.key("text"), "text": "text", "rule": "broken"}).encode()
        + b"\n{unfinished"
    )

    class RecordingFileRuleCache(FileRuleCache):
        def _append(self, *args):
            self.writer_thread = get_ident()
            super()._append(*args)

    async def run():
        cache = RecordingFileRuleCache("test", path, max_entries=1)
        assert cache.get("text") == good
        await cache.save("new", good)
        assert cache.writer_thread != get_ident()
        assert cache.get("text") is None
        assert FileRuleCache("test", path).get("new") == good

    asyncio.run(run())


def test_long_quoted_rule_reaches_the_translator():
    literal = "a" * 6001
    text = f'If the memo is equal to "{literal}", {OUTCOME}'
    result = translation({"fact": "event.memo", "op": "eq", "value": literal})

    class Responses:
        async def create(self, **kwargs):
            assert literal in kwargs["input"][1]["content"]
            return SimpleNamespace(status="completed", output_text=json.dumps({"rule": result}))

    client = SimpleNamespace(responses=Responses())
    translator = OpenAIRuleTranslator(client, "unused", "medium", 1)
    assert asyncio.run(translator.translate(text)) == result


def test_openai_budget_counts_request_windows_across_restarts(tmp_path, monkeypatch):
    now = 100_000.0
    monkeypatch.setattr("app.services.compiler.budget.time", lambda: now)
    path = tmp_path / "budget.sqlite3"
    budget = OpenAIRequestBudget(path, 1, 2, 10_000, Decimal("10"))
    budget.reserve("gpt-6.2-sol", 500, 100)
    restarted = OpenAIRequestBudget(path, 1, 2, 10_000, Decimal("10"))
    with pytest.raises(BudgetLimit, match="request rate limit"):
        restarted.reserve("gpt-6.2-astra", 500, 100)
    now += 61
    restarted.reserve("gpt-6.2-astra", 500, 100)
    now += 61
    with pytest.raises(BudgetLimit, match="request rate limit"):
        restarted.reserve("gpt-6.2-sol", 500, 100)
    now += 86400
    restarted.reserve("gpt-6.2-sol", 500, 100)


def test_openai_budget_reconciles_actual_spend_and_honors_provider_backoff(tmp_path, monkeypatch):
    now = 200_000.0
    monkeypatch.setattr("app.services.compiler.budget.time", lambda: now)
    budget = OpenAIRequestBudget(tmp_path / "budget.sqlite3", 3, 50, 10_000, Decimal("0.06"))
    reserved = budget.reserve("gpt-6.2-sol", 4096, 256)
    with pytest.raises(BudgetLimit, match="spend limit"):
        budget.reserve("gpt-6.2-sol", 4096, 256)
    assert budget.settle(reserved, {
        "input_tokens": 1000, "output_tokens": 100,
        "input_tokens_details": {
            "cached_tokens": 500, "cache_write_tokens": 250, "cache_write_tokens_details": {"ttl_12h_tokens": 100},
        },
    }) == pytest.approx(0.002425)
    rejected = budget.reserve("gpt-6.2-sol", 4096, 256)
    budget.reject(rejected, 18)
    with pytest.raises(BudgetLimit, match="asked the client to wait"):
        budget.reserve("gpt-6.2-sol", 4096, 256)
    now += 18
    budget.reserve("gpt-6.2-sol", 4096, 256)


def test_openai_translator_blocks_before_sending_another_large_request(tmp_path, monkeypatch):
    now = 300_000.0
    monkeypatch.setattr("app.services.compiler.budget.time", lambda: now)
    budget = OpenAIRequestBudget(tmp_path / "budget.sqlite3", 3, 50, 10_000, Decimal("10"))
    result = translation({"fact": "txn.hour", "op": "lt", "value": 6})

    class Responses:
        async def create(self, **kwargs):
            return SimpleNamespace(status="completed", output_text=json.dumps({"rule": result}))

    client = SimpleNamespace(responses=Responses())
    translator = OpenAIRuleTranslator(client, "gpt-6.2-sol", "medium", 1, budget)
    text = "Hold if the hour is less than 6."
    assert asyncio.run(translator.translate(text)) == result
    with pytest.raises(TranslationError, match="token rate limit"):
        asyncio.run(translator.translate(text))
    now += 60
    assert asyncio.run(translator.translate(text)) == result


def test_haiku_decodes_nested_json_conditions_and_records_cost(tmp_path):
    import httpx2

    amount = {"fact": "event.amount", "op": "gt", "value": 100}
    memo = {"fact": "event.memo", "op": "eq", "value": 'pay "now" ' + chr(92) + " ok"}
    expected = translation({"not": {"any": [amount, {"all": [memo]}]}})
    encoded = {**expected, "when": json.dumps(expected["when"])}

    async def respond(request):
        payload = json.loads(request.content)
        assert payload["model"] == "claude-haiku-5-5"
        assert payload["output_config"]["format"]["type"] == "json_schema"
        return httpx2.Response(200, json={
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": json.dumps({"rule": encoded})}],
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 80},
        })

    async def run():
        budget = OpenAIRequestBudget(tmp_path / "anthropic.sqlite3", 3, 50, 100_000, Decimal("0.05"))
        async with httpx2.AsyncClient(base_url="https://api.anthropic.com", transport=httpx2.MockTransport(respond)) as client:
            assert await AnthropicRuleTranslator(client, budget).translate("test rule") == expected

    asyncio.run(run())
    with pytest.raises(TranslationError, match="must be an object"):
        unpack_rule({**expected, "when": "[]"})
    with pytest.raises(TranslationError, match="not valid JSON"):
        unpack_rule({**expected, "when": "{invalid}"})


@pytest.mark.parametrize(
    ("condition", "leaf"),
    [
        (
            "the amount is at least 300 percent of the customer's average monthly outgoing amount",
            {"fact": "txn.amount_pct_of_monthly_avg", "op": "gte", "value": 300},
        ),
        ("the customer is aged at least 60", {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}),
        ("the customer is 60 or more years old", {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}),
        (
            "the largest amount among earlier card payments on the same card in the 120 minutes before this one"
            " is 5000 Taka or more",
            {"fact": "f.card_max_120m", "op": "gte", "value": 5000},
        ),
        (
            "the sum of amounts of earlier outgoing payments (transfers, MFS cash-outs, card payments or bill"
            " payments) from the same account in the 30 minutes before this one, plus this one, is 9000 or more",
            {"fact": "f.out_sum_30m_inc", "op": "gte", "value": 9000},
        ),
    ],
)
def test_guards_accept_common_desk_phrasings(condition, leaf):
    text = f"If {condition}, {OUTCOME}"
    assert check_rule(text, parse_compiled_rule(translation(leaf), "R1")) == []


def test_local_history_binds_the_only_feature_for_an_unstated_current_event_flag():
    text = (
        "If the largest amount among earlier card payments on the same card in the 120 minutes before this one"
        f" is 5000 Taka or more, {OUTCOME}"
    )

    async def run():
        compiled = await RuleCompilerService(None, InMemoryRuleCache("test")).compile(ruleset(text))
        assert compiled.rules[0].when == parse_compiled_rule(
            translation({"fact": "f.card_max_120m", "op": "gte", "value": 5000}), "R1"
        ).when

    asyncio.run(run())


@pytest.mark.parametrize(
    "freeze_words",
    ["freeze this account", "freeze the customer's account", "with the account frozen", "and the account frozen"],
)
def test_freeze_wording_variants_keep_the_freeze(freeze_words):
    text = f"If the amount is more than 10 Taka, decline it as mule activity, {freeze_words}, and keep checking the rest."
    rule = parse_compiled_rule(
        {
            "when": {"fact": "event.amount", "op": "gt", "value": 10},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True},
            "stop": False,
        },
        "R1",
    )
    assert check_rule(text, rule) == []


@pytest.mark.parametrize("third", ["pending", "rejected"])
def test_two_agreeing_checked_samples_accept_without_a_strong_retry(third):
    class Translator:
        def __init__(self):
            self.calls = 0

        async def translate(self, *_):
            self.calls += 1
            assert self.calls <= 3
            if third == "pending" and self.calls == 3:
                await asyncio.Event().wait()
            if third == "rejected" and self.calls == 1:
                return translation({"not": AMOUNT_AND_DAYS})
            return translation(AMOUNT_AND_DAYS)

    async def run():
        translator = Translator()
        cache = InMemoryRuleCache("test")
        compiler = RuleCompilerService(translator, cache)
        compiled = await asyncio.wait_for(compiler.compile(ruleset(AMOUNT_AND_AGE_OF_PAYEE)), 1)
        assert compiled.rules[0] == parse_compiled_rule(translation(AMOUNT_AND_DAYS), "R1")
        assert cache.get(AMOUNT_AND_AGE_OF_PAYEE) is not None

    asyncio.run(run())


def test_deadline_uses_the_checked_candidate_when_other_samples_are_pending():
    text = "Hold it as mule activity if the hour on the 24-hour Dhaka clock is less than 6. Keep checking the rest."
    good = translation({"fact": "txn.hour", "op": "lt", "value": 6})

    class Translator:
        def __init__(self):
            self.calls = 0

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 1:
                await asyncio.sleep(10)
            return good

    async def run():
        compiler = RuleCompilerService(Translator(), InMemoryRuleCache("test"), rule_deadline_seconds=5)
        loop = asyncio.get_running_loop()
        compiled = await compiler.compile_until(ruleset(text), loop.time() + 0.3)
        assert compiled.rules[0] == parse_compiled_rule(good, "R1")
        await compiler.close()

    asyncio.run(run())


def test_finalized_checked_draft_is_cached_for_later_nights():
    class Translator:
        def __init__(self):
            self.calls = 0

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 1:
                await asyncio.sleep(10)
            return translation(AMOUNT_AND_DAYS)

    async def run():
        cache = InMemoryRuleCache("test")
        compiler = RuleCompilerService(Translator(), cache, rule_deadline_seconds=5)
        loop = asyncio.get_running_loop()
        await compiler.compile_until(ruleset(AMOUNT_AND_AGE_OF_PAYEE), loop.time() + 0.3)
        await asyncio.sleep(0.05)
        assert cache.get(AMOUNT_AND_AGE_OF_PAYEE) is not None
        await compiler.close()

    asyncio.run(run())


STRUCTURE_OUTCOME = "hold it for the analysts as mule activity, and keep checking the rest."


def _leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


@pytest.mark.parametrize(
    ("condition", "correct", "wrong"),
    [
        (
            "the amount is more than 20000 Taka",
            _leaf("event.amount", "gt", 20000),
            {"not": _leaf("event.amount", "gt", 20000)},
        ),
        (
            "it is not the case that either the amount is less than 100 or the customer is aged 60 or more",
            {"not": {"any": [_leaf("event.amount", "lt", 100), _leaf("event.customer.age_band", "eq", "60+")]}},
            {"any": [{"not": _leaf("event.amount", "lt", 100)}, _leaf("event.customer.age_band", "eq", "60+")]},
        ),
        (
            "the hour on a Dhaka clock is less than 6 and the location is home equals false",
            {"all": [_leaf("txn.hour", "lt", 6), _leaf("txn.geo_is_home", "eq", False)]},
            {"any": [_leaf("txn.hour", "lt", 6), _leaf("txn.geo_is_home", "eq", False)]},
        ),
        (
            "the hour on a Dhaka clock is less than 6 and the location is home equals false",
            {"all": [_leaf("txn.hour", "lt", 6), _leaf("txn.geo_is_home", "eq", False)]},
            {"all": [_leaf("txn.hour", "lt", 6), _leaf("txn.geo_is_home", "eq", True)]},
        ),
        (
            "the number of different accounts that sent earlier transfers to the same payee account in the 60"
            " minutes before this one, not counting this transfer, is 3 or more",
            _leaf("f.payers_60m", "gte", 3),
            _leaf("f.senders_to_cp_60m", "gte", 3),
        ),
        (
            "the customer added this payee as a beneficiary 30 minutes ago or less",
            _leaf("counterparty.mins_since_beneficiary_add", "lte", 30),
            _leaf("f.mins_since_device_change", "lte", 30),
        ),
        (
            "both the transfer is sent by RTGS and the customer is in the elderly segment",
            {"all": [_leaf("event.rail", "eq", "RTGS"), _leaf("event.customer.segment", "eq", "ELDERLY")]},
            {"all": [_leaf("event.rail", "eq", "RTGS"), _leaf("event.customer.age_band", "eq", "ELDERLY")]},
        ),
        (
            "both the transfer is sent by RTGS and the customer is in the elderly segment",
            {"all": [_leaf("event.rail", "eq", "RTGS"), _leaf("event.customer.segment", "eq", "ELDERLY")]},
            {"all": [_leaf("event.rail", "eq", "RTGS")]},
        ),
        (
            "the bank's analysts have confirmed the payee as a fraudster",
            _leaf("counterparty.confirmed_fraud", "eq", True),
            _leaf("counterparty.confirmed_fraud", "eq", False),
        ),
        (
            "all of an empty list of conditions are met, which is always true",
            {"all": []},
            {"not": {"all": []}},
        ),
    ],
)
def test_structure_checks_separate_correct_from_wrong_translations(condition, correct, wrong):
    text = f"If {condition}, {STRUCTURE_OUTCOME}"
    assert check_rule(text, parse_compiled_rule(translation(correct), "R1")) == []
    assert check_rule(text, parse_compiled_rule(translation(wrong), "R1"))


@pytest.mark.parametrize(
    ("condition", "when"),
    [
        (
            "any one of these: the amount is more than 9000 Taka; the customer's account was opened less than 30"
            " days ago; the customer was last active 200 days or more before tonight",
            {"any": [
                _leaf("event.amount", "gt", 9000),
                _leaf("event.customer.account_age_days", "lt", 30),
                _leaf("event.customer.last_active_days", "gte", 200),
            ]},
        ),
        (
            "it is not the case that both the payee was first paid 30 days ago or more and the transfer is sent"
            " by NPSB",
            {"not": {"all": [_leaf("counterparty.first_seen_days", "gte", 30), _leaf("event.rail", "eq", "NPSB")]}},
        ),
        (
            "the customer's latest device change was 15 minutes ago or less",
            _leaf("f.mins_since_device_change", "lte", 15),
        ),
        (
            "the number of different accounts that sent transfers to the same payee account in the 60 minutes"
            " before this one, counting this one, is 3 or more",
            _leaf("f.senders_to_cp_60m", "gte", 3),
        ),
        (
            "when three things are all true: the hour on a Dhaka clock is less than 6, the customer was last"
            " active 100 days or more before tonight, and the amount is more than 5 Taka",
            {"all": [
                _leaf("txn.hour", "lt", 6),
                _leaf("event.customer.last_active_days", "gte", 100),
                _leaf("event.amount", "gt", 5),
            ]},
        ),
    ],
)
def test_structure_checks_accept_correct_desk_phrasings(condition, when):
    text = f"If {condition}, {STRUCTURE_OUTCOME}"
    assert check_rule(text, parse_compiled_rule(translation(when), "R1")) == []


_PAYER_COUNT = "the number of distinct sending accounts among earlier transfers to the same payee account"
_PAYER_WINDOW = f"{_PAYER_COUNT} in the 60 minutes before this one"
_PAYER_BOTH = (
    f"both {_PAYER_WINDOW}, excluding this transfer, is at least 3 and "
    f"{_PAYER_WINDOW}, including this transfer, is at least 5"
)
_PAYER_BOTH_WHEN = {"all": [_leaf("f.payers_60m", "gte", 3), _leaf("f.senders_to_cp_60m", "gte", 5)]}


@pytest.mark.parametrize(
    ("condition", "correct", "wrong"),
    [
        (
            "the amount is more than 20 Taka",
            _leaf("event.amount", "gt", 20),
            {"not": _leaf("event.amount", "gt", 20)},
        ),
        (
            "the amount is more than 20 Taka and the Dhaka clock's hour is less than 6",
            {"all": [_leaf("event.amount", "gt", 20), _leaf("txn.hour", "lt", 6)]},
            {"any": [_leaf("event.amount", "gt", 20), _leaf("txn.hour", "lt", 6)]},
        ),
        (
            "it is not the case that either the amount is at least 20 or the amount is less than 10",
            {"not": {"any": [_leaf("event.amount", "gte", 20), _leaf("event.amount", "lt", 10)]}},
            {"any": [{"not": _leaf("event.amount", "gte", 20)}, _leaf("event.amount", "lt", 10)]},
        ),
        (
            "either both the amount is more than 20 and the amount is less than 40 or the amount is at least 60",
            {"any": [{"all": [_leaf("event.amount", "gt", 20), _leaf("event.amount", "lt", 40)]},
                     _leaf("event.amount", "gte", 60)]},
            {"all": [{"any": [_leaf("event.amount", "gt", 20), _leaf("event.amount", "lt", 40)]},
                     _leaf("event.amount", "gte", 60)]},
        ),
        (
            _PAYER_BOTH,
            _PAYER_BOTH_WHEN,
            {"all": [_leaf("f.senders_to_cp_60m", "gte", 3), _leaf("f.payers_60m", "gte", 5)]},
        ),
    ],
)
def test_required_checks_cannot_be_bypassed_when_the_deadline_settles(condition, correct, wrong):
    text = f"Hold it as mule activity if {condition}. Keep checking the rest."
    assert check_rule(text, parse_compiled_rule(translation(correct), "R1")) == []
    assert check_rule(text, parse_compiled_rule(translation(wrong), "R1"), include_advisory=False)

    class Translator:
        calls = 0

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 1:
                await asyncio.Event().wait()
            return translation(wrong)

    async def run():
        translator = Translator()
        cache = InMemoryRuleCache("test")
        cache.put(text, translation(wrong))
        compiler = RuleCompilerService(translator, cache)
        try:
            with pytest.raises(TimeoutError):
                await compiler.compile_until(ruleset(text), asyncio.get_running_loop().time() + 0.08)
            assert translator.calls > 1
            assert compiler.provisional(ruleset(text)) is None
        finally:
            await compiler.close()

    asyncio.run(run())


@pytest.mark.parametrize("finish", [True, False])
def test_conflicting_checked_rules_do_not_settle_by_vote_without_agreement(finish):
    text = "Hold it as mule activity if the payee is on the desk's unnamed list. Keep checking the rest."

    class Translator:
        calls = 0

        async def translate(self, *_):
            self.calls += 1
            if self.calls > 2 and not finish:
                await asyncio.Event().wait()
            return translation(_leaf(f"undefined.desk_list_{self.calls}", "eq", True))

    async def run():
        compiler = RuleCompilerService(Translator(), InMemoryRuleCache("test"), fast_samples=2)
        try:
            if finish:
                with pytest.raises(CompilationFailed):
                    await compiler.compile(ruleset(text))
            else:
                with pytest.raises(TimeoutError):
                    await compiler.compile_until(ruleset(text), asyncio.get_running_loop().time() + 0.08)
            assert compiler.provisional(ruleset(text)) is None
        finally:
            await compiler.close()

    asyncio.run(run())


def test_known_grouping_and_distinct_counts_compile_with_no_provider():
    condition = (
        'it is not the case that either the memo is equal to "and; or" or '
        f"{_PAYER_BOTH}"
    )
    when = {"not": {"any": [_leaf("event.memo", "eq", "and; or"), _PAYER_BOTH_WHEN]}}

    async def run():
        compiler = RuleCompilerService(None, InMemoryRuleCache("test"))
        result = await compiler.compile(ruleset(f"If {condition}, {OUTCOME}"))
        assert result.rules == (parse_compiled_rule(translation(when), "R1"),)

    asyncio.run(run())


def test_wrong_distinct_count_update_keeps_the_previous_ruleset_active():
    class Translator:
        async def translate(self, *_):
            return translation(_leaf("f.senders_to_cp_60m", "gte", 3))

    async def run():
        compiler = RuleCompilerService(Translator(), InMemoryRuleCache("test"), fast_samples=2, strong_samples=1,
                                       max_strong_calls=1)
        service = DecideService(
            InMemorySessionRepository(), EventValidator(), BankService(FactService(), RuleEngine()), compiler,
        )
        initial = {"version": "initial", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
            {"id": "current", "priority": 1, "enabled": True, "text": f"If the amount is more than 20 Taka, {OUTCOME}"},
        ]}
        replacement = {**initial, "version": "replacement", "rules": [
            {"id": "invalid", "priority": 1, "enabled": True,
             "text": f"Hold it as mule activity if {_PAYER_WINDOW}, excluding this transfer, is at least 3. "
                     "Keep checking the rest."},
        ]}
        start = event(1, "SESSION_START", config={**EVENTS[1]["config"], "rules": initial})
        update = event(2, "RULES_UPDATE", rules=replacement)
        try:
            assert (await service.handle(start))[0] == 200
            failed = (422, {"error": "COMPILATION_FAILED"})
            assert await service.handle(update) == failed
            assert await service.handle(update) == failed
            status, body = await service.handle(event(3, "CARD_TXN", amount=100))
            assert (status, body["decision"], body["matched_rules"]) == (200, "HOLD", ["current"])
        finally:
            await service.close()
            await compiler.close()

    asyncio.run(run())
