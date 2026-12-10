from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.repositories.rule_cache import RuleCacheRepository
from app.schemas.rules import (
    CompiledRule,
    CompiledRuleset,
    Ruleset,
    RuleShapeError,
    RuleText,
    compiled_rule_to_json,
    parse_compiled_rule,
)
from app.services.compiler.guards import check_rule, enforce_outcome, rule_signature, sanitize_facts
from app.services.compiler.llm import ReasoningEffort, RuleTranslator, TranslationError

logger = logging.getLogger(__name__)


class CompilationFailed(Exception):
    pass


@dataclass(slots=True)
class Candidate:
    raw: dict[str, Any] | None
    rule: CompiledRule | None
    problems: list[str] = field(default_factory=list)
    strong: bool = False

    @property
    def valid(self) -> bool:
        return self.rule is not None and not self.problems


class RuleCompilerService:
    def __init__(
        self,
        translator: RuleTranslator,
        cache: RuleCacheRepository,
        fast_samples: int = 3,
        strong_samples: int = 2,
        max_strong_calls: int = 4,
        fast_model: str | None = None,
        fast_effort: ReasoningEffort = "none",
        strong_model: str | None = None,
        strong_effort: ReasoningEffort = "low",
        rule_deadline_seconds: float = 60.0,
        max_concurrency: int = 24,
    ) -> None:
        self.translator = translator
        self.cache = cache
        self.fast_samples = max(0, fast_samples)
        self.strong_samples = max(1, strong_samples)
        self.max_strong_calls = max(self.strong_samples, max_strong_calls)
        self.fast_model = fast_model
        self.fast_effort = fast_effort
        self.strong_model = strong_model
        self.strong_effort = strong_effort
        self.rule_deadline_seconds = rule_deadline_seconds
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._inflight: dict[str, asyncio.Task[CompiledRule | None]] = {}
        self._provisional: dict[str, CompiledRule] = {}

    def provisional(self, ruleset: Ruleset) -> CompiledRuleset | None:
        rules: list[CompiledRule] = []
        for rule in ruleset.evaluation_order():
            found = self._from_cache(rule)
            if found is None:
                draft = self._provisional.get(rule.text)
                if draft is None:
                    return None
                found = CompiledRule(id=rule.id, when=draft.when, then=draft.then, stop=draft.stop)
            rules.append(found)
        return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, tuple(rules))

    def _remember(self, text: str, candidates: list[Candidate]) -> None:
        draft = self._best_effort(text, candidates)
        if draft is not None:
            self._provisional[text] = draft

    def prewarm(self, ruleset: Ruleset) -> None:
        for rule in ruleset.evaluation_order():
            if self.cache.get(rule.text) is None and rule.text not in self._inflight:
                self._start(rule.text)

    async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
        ordered = ruleset.evaluation_order()
        results = await asyncio.gather(*(self._shared(rule) for rule in ordered))
        failed = [rule.id for rule, result in zip(ordered, results, strict=True) if result is None]
        if failed:
            raise CompilationFailed(f"could not compile {', '.join(failed)}")
        return CompiledRuleset(
            version=ruleset.version,
            default_decision=ruleset.default_decision,
            default_reason=ruleset.default_reason,
            rules=tuple(r for r in results if r is not None),
        )

    def _start(self, text: str) -> asyncio.Task[CompiledRule | None]:
        task = asyncio.create_task(self._compile_text(text))
        self._inflight[text] = task
        task.add_done_callback(lambda _: self._inflight.pop(text, None))
        return task

    async def _shared(self, rule: RuleText) -> CompiledRule | None:
        cached = self._from_cache(rule)
        if cached is not None:
            return cached
        task = self._inflight.get(rule.text) or self._start(rule.text)
        result = await asyncio.shield(task)
        if result is None:
            return None
        return CompiledRule(id=rule.id, when=result.when, then=result.then, stop=result.stop)

    def _from_cache(self, rule: RuleText) -> CompiledRule | None:
        cached = self.cache.get(rule.text)
        if cached is None:
            return None
        try:
            compiled = parse_compiled_rule({**cached, "id": rule.id}, rule.id)
        except RuleShapeError:
            return None
        if check_rule(rule.text, compiled):
            return None
        return compiled

    async def _compile_text(self, text: str) -> CompiledRule | None:
        try:
            return await asyncio.wait_for(self._negotiate(text), self.rule_deadline_seconds)
        except TimeoutError:
            logger.warning("Rule compile timed out", extra={"fields": {"text": text[:200]}})
            return None

    async def _sample(
        self,
        text: str,
        strong: bool,
        feedback: list[str] | None = None,
        previous: dict[str, Any] | None = None,
    ) -> Candidate:
        effort = self.strong_effort if strong else self.fast_effort
        model = self.strong_model if strong else self.fast_model
        async with self._semaphore:
            try:
                raw = await self.translator.translate(text, feedback, previous, effort, model)
            except TranslationError as error:
                logger.warning("Rule translation failed", extra={"fields": {"error": str(error)}})
                return Candidate(None, None, [str(error)], strong=strong)
        try:
            rule = parse_compiled_rule({**raw, "id": "_"}, "_")
        except RuleShapeError as error:
            return Candidate(raw, None, [f"invalid rule shape: {error}"], strong=strong)
        return Candidate(raw, rule, check_rule(text, rule), strong=strong)

    def _accept(self, text: str, rule: CompiledRule) -> CompiledRule:
        self._provisional.pop(text, None)
        self.cache.put(text, {k: v for k, v in compiled_rule_to_json(rule).items() if k != "id"})
        return rule

    async def _negotiate(self, text: str) -> CompiledRule | None:
        fast: list[Candidate] = []
        if self.fast_samples:
            fast = list(await asyncio.gather(*(self._sample(text, False) for _ in range(self.fast_samples))))
            signatures = {rule_signature(c.rule) for c in fast if c.valid and c.rule is not None}
            if len(signatures) == 1 and all(c.valid for c in fast):
                assert fast[0].rule is not None
                return self._accept(text, fast[0].rule)
            self._remember(text, fast)

        anchor = next((c for c in fast if c.raw is not None and not c.valid), None)
        feedback = anchor.problems if anchor is not None else None
        strong: list[Candidate] = list(
            await asyncio.gather(
                *(
                    self._sample(text, True, feedback if i == 0 else None, anchor.raw if anchor and i == 0 else None)
                    for i in range(self.strong_samples)
                )
            )
        )
        calls = self.strong_samples

        while True:
            decided = self._consensus(strong, fast)
            if decided is not None:
                return self._accept(text, decided)
            if calls >= self.max_strong_calls:
                break
            self._remember(text, strong + fast)
            failing = next((c for c in reversed(strong) if c.raw is not None and not c.valid), None)
            strong.append(
                await self._sample(
                    text,
                    True,
                    failing.problems if failing else None,
                    failing.raw if failing else None,
                )
            )
            calls += 1

        fallback = self._best_effort(text, strong + fast)
        logger.warning(
            "Rule compiled without full agreement",
            extra={
                "fields": {
                    "text": text[:300],
                    "chosen": compiled_rule_to_json(fallback) if fallback else None,
                    "problems": [c.problems for c in strong + fast],
                }
            },
        )
        return fallback

    def _consensus(self, strong: list[Candidate], fast: list[Candidate]) -> CompiledRule | None:
        strong_valid = [c.rule for c in strong if c.valid and c.rule is not None]
        if not strong_valid:
            return None
        votes = Counter(rule_signature(r) for r in strong_valid)
        signature, count = votes.most_common(1)[0]
        if count >= 2 or len(strong_valid) == 1 and self.strong_samples == 1:
            return next(r for r in strong_valid if rule_signature(r) == signature)
        fast_signatures = {rule_signature(c.rule) for c in fast if c.valid and c.rule is not None}
        for rule in strong_valid:
            if rule_signature(rule) in fast_signatures:
                return rule
        return None

    def _best_effort(self, text: str, candidates: list[Candidate]) -> CompiledRule | None:
        valid = [c for c in candidates if c.valid and c.rule is not None]
        if valid:
            valid.sort(key=lambda c: not c.strong)
            votes = Counter(rule_signature(c.rule) for c in valid if c.rule is not None)
            best = max(votes, key=lambda sig: (votes[sig], any(c.strong and c.rule is not None and rule_signature(c.rule) == sig for c in valid)))
            return next(c.rule for c in valid if c.rule is not None and rule_signature(c.rule) == best)
        parsed = [c for c in candidates if c.rule is not None]
        if not parsed:
            return None
        parsed.sort(key=lambda c: (len(c.problems), not c.strong))
        assert parsed[0].rule is not None
        return enforce_outcome(text, sanitize_facts(parsed[0].rule))
