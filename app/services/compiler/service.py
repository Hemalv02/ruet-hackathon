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
from app.services.compiler.llm import BatchRuleTranslator, ReasoningEffort, RuleTranslator, TranslationError
from app.services.compiler.local import compile_local

logger = logging.getLogger(__name__)
MAX_RECENT_DRAFTS = 512
MAX_PENDING_RULES = 256
MIN_BATCH_SIZE = 3
MAX_BATCH_SIZE = 5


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


BatchSamples = dict[str, list[Candidate]]


class RuleCompilerService:
    def __init__(
        self,
        translator: RuleTranslator | None,
        cache: RuleCacheRepository,
        fast_samples: int = 3,
        strong_samples: int = 2,
        max_strong_calls: int = 4,
        fast_model: str | None = None,
        fast_effort: ReasoningEffort = "none",
        strong_model: str | None = None,
        strong_effort: ReasoningEffort = "low",
        rule_deadline_seconds: float = 60.0,
        max_concurrency: int = 96,
        max_pending_rules: int = MAX_PENDING_RULES,
        batch_effort: ReasoningEffort = "low",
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
        self.max_pending_rules = max_pending_rules
        self.batch_effort = batch_effort
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._inflight: dict[str, asyncio.Task[CompiledRule | None]] = {}
        self._batches: set[asyncio.Task[BatchSamples]] = set()
        self._provisional: OrderedDict[str, CompiledRule] = OrderedDict()
        self._salvaged: OrderedDict[str, CompiledRule] = OrderedDict()
        self._keeping: set[asyncio.Task[None]] = set()

    def provisional(self, ruleset: Ruleset) -> CompiledRuleset | None:
        rules: list[CompiledRule] = []
        for rule in ruleset.evaluation_order():
            found = self._available(rule)
            if found is None:
                draft = self._provisional.get(rule.text) or self._salvaged.get(rule.text)
                if draft is None:
                    return None
                found = self._with_id(draft, rule.id)
            rules.append(found)
        return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, tuple(rules))

    def _salvage(self, text: str, candidates: list[Candidate]) -> None:
        rule = self._best_effort(candidates) or self._last_resort(text, candidates) or self._any_parsed(text, candidates)
        if rule is None:
            return
        self._salvaged[text] = rule
        self._salvaged.move_to_end(text)
        if len(self._salvaged) > MAX_RECENT_DRAFTS:
            self._salvaged.popitem(last=False)

    def _remember(self, text: str, candidates: list[Candidate]) -> None:
        self._salvage(text, candidates)
        checked = [candidate.rule for candidate in candidates if candidate.valid and candidate.rule is not None]
        if len({rule_signature(rule) for rule in checked}) != 1:
            self._provisional.pop(text, None)
            return
        self._provisional[text] = checked[0]
        self._provisional.move_to_end(text)
        if len(self._provisional) > MAX_RECENT_DRAFTS:
            self._provisional.popitem(last=False)

    def prewarm(self, ruleset: Ruleset) -> None:
        try:
            self._prepare(ruleset.evaluation_order())
        except CompilationFailed:
            return

    async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
        ordered = ruleset.evaluation_order()
        compiled, pending = self._prepare(ordered)
        results = await asyncio.gather(*(asyncio.shield(task) for task in pending.values()))
        compiled.update((text, result) for text, result in zip(pending, results, strict=True) if result is not None)
        failed = [rule.id for rule in ordered if rule.text not in compiled]
        if failed:
            raise CompilationFailed(f"could not compile {', '.join(failed)}")
        return CompiledRuleset(
            version=ruleset.version,
            default_decision=ruleset.default_decision,
            default_reason=ruleset.default_reason,
            rules=tuple(self._with_id(compiled[rule.text], rule.id) for rule in ordered),
        )

    async def compile_until(self, ruleset: Ruleset, deadline: float) -> CompiledRuleset:
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        settle_at = deadline - min(0.15, remaining / 5)
        try:
            async with asyncio.timeout_at(settle_at):
                return await self.compile(ruleset)
        except TimeoutError:
            available = self.provisional(ruleset)
            if available is None:
                raise
            logger.warning("Finalized ruleset from the best available translations")
            for rule in ruleset.evaluation_order():
                draft = self._provisional.get(rule.text)
                if draft is not None and self._available(rule) is None:
                    keep = asyncio.create_task(self._keep(rule.text, draft))
                    self._keeping.add(keep)
                    keep.add_done_callback(self._keeping.discard)
            return available

    async def _keep(self, text: str, rule: CompiledRule) -> None:
        try:
            await self.cache.save(text, {k: v for k, v in compiled_rule_to_json(rule).items() if k != "id"})
        except Exception:
            logger.exception("Could not cache a finalized translation")

    def _prepare(
        self, ordered: list[RuleText]
    ) -> tuple[dict[str, CompiledRule], dict[str, asyncio.Task[CompiledRule | None]]]:
        compiled: dict[str, CompiledRule] = {}
        pending: dict[str, asyncio.Task[CompiledRule | None]] = {}
        missing: list[str] = []
        for text, rule in {rule.text: rule for rule in ordered}.items():
            if (ready := self._available(rule)) is not None:
                compiled[text] = ready
            elif (task := self._inflight.get(text)) is not None:
                pending[text] = task
            else:
                missing.append(text)
        if missing:
            if self.translator is None:
                raise CompilationFailed("model translation is required but no provider is configured")
            if len(self._inflight) + len(missing) > self.max_pending_rules:
                raise CompilationFailed("rule translation queue is full")
        self._start_missing(missing, pending)
        return compiled, pending

    def _start_missing(self, missing: list[str], pending: dict[str, asyncio.Task[CompiledRule | None]]) -> None:
        translator = self.translator
        if self.fast_samples and isinstance(translator, BatchRuleTranslator):
            while len(missing) >= MIN_BATCH_SIZE:
                texts = tuple(missing[:MAX_BATCH_SIZE])
                del missing[:MAX_BATCH_SIZE]
                batch = asyncio.create_task(self._batch_samples(translator, texts))
                self._batches.add(batch)
                batch.add_done_callback(self._batches.discard)
                pending.update((text, self._start(text, batch)) for text in texts)
        pending.update((text, self._start(text)) for text in missing)

    def _start(self, text: str, batch: asyncio.Task[BatchSamples] | None = None) -> asyncio.Task[CompiledRule | None]:
        task = asyncio.create_task(self._compile_text(text, batch))
        self._inflight[text] = task
        task.add_done_callback(lambda _: self._inflight.pop(text, None))
        return task

    async def close(self) -> None:
        tasks = (*self._inflight.values(), *self._batches)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _with_id(rule: CompiledRule, rule_id: str) -> CompiledRule:
        return CompiledRule(id=rule_id, when=rule.when, then=rule.then, stop=rule.stop)

    def _available(self, rule: RuleText) -> CompiledRule | None:
        if (local := compile_local(rule)) is not None:
            return local
        cached = self.cache.get(rule.text)
        if not isinstance(cached, dict):
            return None
        try:
            compiled = parse_compiled_rule({**cached, "id": rule.id}, rule.id)
        except (ValueError, TypeError, RecursionError):
            return None
        if check_rule(rule.text, compiled):
            return None
        return compiled

    async def _compile_text(self, text: str, batch: asyncio.Task[BatchSamples] | None) -> CompiledRule | None:
        try:
            return await asyncio.wait_for(self._negotiate(text, batch), self.rule_deadline_seconds)
        except TimeoutError:
            logger.warning("Rule compile timed out")
            draft = self._provisional.get(text)
            if draft is not None:
                return await self._accept(text, draft)
            return self._salvaged.get(text)
        except Exception:
            logger.exception("Rule compilation failed")
            return self._provisional.get(text) or self._salvaged.get(text)

    async def _sample(
        self,
        text: str,
        strong: bool,
        feedback: list[str] | None = None,
        previous: dict[str, Any] | None = None,
    ) -> Candidate:
        effort = self.strong_effort if strong else self.fast_effort
        model = self.strong_model if strong else self.fast_model
        assert self.translator is not None
        async with self._semaphore:
            try:
                raw = await self.translator.translate(text, feedback, previous, effort, model)
            except TranslationError as error:
                logger.warning("Rule translation failed", extra={"fields": {"error": str(error)}})
                return Candidate(None, None, [str(error)], strong=strong)
        return self._candidate(text, raw, strong=strong)

    @staticmethod
    def _candidate(text: str, raw: dict[str, Any], *, strong: bool = False) -> Candidate:
        try:
            rule = parse_compiled_rule({**raw, "id": "_"}, "_")
        except RuleShapeError as error:
            return Candidate(raw, None, [f"invalid rule shape: {error}"], strong=strong)
        return Candidate(raw, rule, check_rule(text, rule), strong=strong)

    async def _sample_batch(self, translator: BatchRuleTranslator, texts: tuple[str, ...]) -> tuple[Candidate, ...]:
        async with self._semaphore:
            try:
                translations = await translator.translate_batch(texts, self.batch_effort, self.fast_model)
                if len(translations) != len(texts):
                    raise TranslationError("batch returned an unexpected number of rules")
            except TranslationError as error:
                logger.warning("Batch rule translation failed", extra={"fields": {"error": str(error)}})
                return tuple(Candidate(None, None, [str(error)]) for _ in texts)
        return tuple(self._candidate(text, raw) for text, raw in zip(texts, translations, strict=True))

    async def _batch_samples(self, translator: BatchRuleTranslator, texts: tuple[str, ...]) -> BatchSamples:
        samples: BatchSamples = {text: [] for text in texts}
        tasks = [asyncio.create_task(self._sample_batch(translator, texts)) for _ in range(self.fast_samples)]
        try:
            async with asyncio.timeout(self.rule_deadline_seconds):
                for task in asyncio.as_completed(tasks):
                    for text, candidate in zip(texts, await task, strict=True):
                        samples[text].append(candidate)
                        self._remember(text, samples[text])
                    if all(self._agreed(samples[text]) is not None for text in texts):
                        break
        except TimeoutError:
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return samples

    def _agreed(self, fast: list[Candidate]) -> CompiledRule | None:
        valid = [c.rule for c in fast if c.valid and c.rule is not None]
        if not valid or len({rule_signature(rule) for rule in valid}) != 1:
            return None
        if len(fast) == self.fast_samples and len(valid) == len(fast):
            return valid[0]
        if len(valid) >= 2 and len(valid) == len(fast):
            return valid[0]
        return None

    async def _accept(self, text: str, rule: CompiledRule) -> CompiledRule:
        await self.cache.save(text, {k: v for k, v in compiled_rule_to_json(rule).items() if k != "id"})
        self._provisional.pop(text, None)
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

    async def _negotiate(self, text: str, batch: asyncio.Task[BatchSamples] | None) -> CompiledRule | None:
        fast: list[Candidate] = []
        if self.fast_samples:
            if batch is not None:
                fast = (await asyncio.shield(batch))[text]
            else:
                async with aclosing(self._sample_group(text, self.fast_samples, False)) as samples:
                    async for candidate in samples:
                        fast.append(candidate)
                        self._remember(text, fast)
                        if self._agreed(fast) is not None:
                            break
            if (agreed := self._agreed(fast)) is not None:
                return await self._accept(text, agreed)

        anchor = next((c for c in fast if c.raw is not None and not c.valid), None)
        strong: list[Candidate] = []
        async with aclosing(self._sample_group(text, self.strong_samples, True, anchor)) as samples:
            async for candidate in samples:
                strong.append(candidate)
                self._remember(text, strong + fast)
                if decided := self._consensus(strong, fast):
                    return await self._accept(text, decided)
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
                return await self._accept(text, decided)

        fallback = self._best_effort(strong + fast)
        message = "Rule compiled without full agreement"
        if fallback is None:
            fallback = self._last_resort(text, strong + fast)
            message = "Rule compiled despite advisory checks"
        if fallback is None:
            fallback = self._any_parsed(text, strong + fast)
            message = "Rule compiled despite failed checks" if fallback is not None else "No viable translation"
        logger.warning(
            message,
            extra={
                "fields": {
                    "samples": len(strong) + len(fast),
                    "guard_findings": sum(len(candidate.problems) for candidate in strong + fast),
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

    def _any_parsed(self, text: str, candidates: list[Candidate]) -> CompiledRule | None:
        parsed = [c for c in candidates if c.rule is not None]
        if not parsed:
            return None
        votes = Counter(rule_signature(c.rule) for c in parsed if c.rule is not None)
        best = min(
            parsed,
            key=lambda c: (len(c.problems), -votes[rule_signature(c.rule)] if c.rule else 0, not c.strong),
        )
        assert best.rule is not None
        return enforce_outcome(text, sanitize_facts(best.rule))

    def _last_resort(self, text: str, candidates: list[Candidate]) -> CompiledRule | None:
        for candidate in sorted(candidates, key=lambda c: (len(c.problems), not c.strong)):
            if candidate.rule is None:
                continue
            repaired = enforce_outcome(text, sanitize_facts(candidate.rule))
            if not check_rule(text, repaired, include_advisory=False):
                return repaired
        return None
