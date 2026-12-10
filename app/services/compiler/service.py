from __future__ import annotations

import asyncio
import logging
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from contextlib import aclosing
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
MAX_RECENT_DRAFTS = 512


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
        self._provisional: OrderedDict[str, CompiledRule] = OrderedDict()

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
        draft = self._best_effort(candidates)
        if draft is not None:
            self._provisional[text] = draft
            self._provisional.move_to_end(text)
            if len(self._provisional) > MAX_RECENT_DRAFTS:
                self._provisional.popitem(last=False)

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
            return self._provisional.get(text)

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

    async def _sample_group(
        self, text: str, count: int, strong: bool, anchor: Candidate | None = None
    ) -> AsyncIterator[Candidate]:
        tasks = [
            asyncio.create_task(
                self._sample(
                    text,
                    strong,
                    anchor.problems if i == 0 and anchor is not None else None,
                    anchor.raw if i == 0 and anchor is not None else None,
                )
            )
            for i in range(count)
        ]
        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _negotiate(self, text: str) -> CompiledRule | None:
        fast: list[Candidate] = []
        if self.fast_samples:
            async with aclosing(self._sample_group(text, self.fast_samples, False)) as samples:
                async for candidate in samples:
                    fast.append(candidate)
                    self._remember(text, fast)
            signatures = {rule_signature(c.rule) for c in fast if c.valid and c.rule is not None}
            if len(signatures) == 1 and all(c.valid for c in fast):
                assert fast[0].rule is not None
                return self._accept(text, fast[0].rule)

        anchor = next((c for c in fast if c.raw is not None and not c.valid), None)
        strong: list[Candidate] = []
        async with aclosing(self._sample_group(text, self.strong_samples, True, anchor)) as samples:
            async for candidate in samples:
                strong.append(candidate)
                self._remember(text, strong + fast)
                if decided := self._consensus(strong, fast):
                    return self._accept(text, decided)
        calls = self.strong_samples

        while calls < self.max_strong_calls:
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
            self._remember(text, strong + fast)
            if decided := self._consensus(strong, fast):
                return self._accept(text, decided)

        fallback = self._best_effort(strong + fast)
        message = "Rule compiled without full agreement"
        if fallback is None:
            fallback = self._last_resort(text, strong + fast)
            message = "Rule compiled despite advisory checks" if fallback is not None else "No viable translation"
        logger.warning(
            message,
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

    def _best_effort(self, candidates: list[Candidate]) -> CompiledRule | None:
        valid = [(rule_signature(c.rule), c) for c in candidates if c.valid and c.rule is not None]
        if not valid:
            return None
        votes = Counter(signature for signature, _ in valid)
        _, best = max(valid, key=lambda item: (votes[item[0]], item[1].strong))
        return best.rule

    def _last_resort(self, text: str, candidates: list[Candidate]) -> CompiledRule | None:
        for candidate in sorted(candidates, key=lambda c: (len(c.problems), not c.strong)):
            if candidate.rule is None:
                continue
            repaired = enforce_outcome(text, sanitize_facts(candidate.rule))
            if not check_rule(text, repaired, include_advisory=False):
                return repaired
        return None
