from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from app.repositories.sessions import SessionRepository
from app.schemas.enums import RULESET_TYPES, ErrorCode, EventType
from app.schemas.errors import ContractError
from app.schemas.events import Event
from app.schemas.responses import ACK_BODY
from app.schemas.rules import CompiledRuleset, Ruleset
from app.schemas.session import (
    AccountState,
    LiveRules,
    NightSession,
    PendingEvent,
    RuleActivation,
    SessionConfig,
    StoredResponse,
)
from app.services.bank import BankService
from app.services.validation import EventValidator

logger = logging.getLogger(__name__)

Reply = tuple[int, dict[str, Any]]


class RuleCompiler(Protocol):
    async def compile(self, ruleset: Ruleset) -> CompiledRuleset: ...

    def prewarm(self, ruleset: Ruleset) -> None: ...

    def provisional(self, ruleset: Ruleset) -> CompiledRuleset | None: ...


def _error(code: ErrorCode) -> Reply:
    error = ContractError(code)
    return error.status, error.body()


def _ack() -> Reply:
    return 200, dict(ACK_BODY)


class DecideService:
    def __init__(
        self,
        repository: SessionRepository,
        validator: EventValidator,
        bank: BankService,
        compiler: RuleCompiler | None = None,
        compile_wait_seconds: float = 6.0,
        response_deadline_seconds: float = 7.5,
    ) -> None:
        self.repository = repository
        self.validator = validator
        self.bank = bank
        self.compiler = compiler
        self.compile_wait_seconds = compile_wait_seconds
        self.response_deadline_seconds = response_deadline_seconds
        self._background: set[asyncio.Task[Any]] = set()

    async def handle(self, raw: bytes) -> Reply:
        arrived = asyncio.get_running_loop().time()
        try:
            event = self.validator.parse(raw)
        except ContractError as error:
            return error.status, error.body()

        session = self.repository.get(event.session_id)
        if session is None:
            if event.type is not EventType.SESSION_START:
                return _error(ErrorCode.UNKNOWN_SESSION)
            session = self.repository.add(self._new_session(event))

        # Admission runs on the event loop without awaiting the ledger worker.
        # A request arriving after a gap deadline cannot fill it before its timer runs.
        while session.gap_timer is not None and session.gap_timer.when() <= arrived:
            self._skip_gap(session, session.gap_timer.when())
        admitted = self._admit(session, event, arrived)
        if not isinstance(admitted, asyncio.Future):
            return admitted
        self._advance(session, arrived)
        return await asyncio.shield(admitted)

    def _new_session(self, event: Event) -> NightSession:
        config = event.data["config"]
        return NightSession(
            session_id=event.session_id,
            config=SessionConfig.from_json(config),
            accounts={
                a["account_id"]: AccountState(a["account_id"], a["customer_id"], a["balance"])
                for a in config["accounts"]
            },
        )

    def _admit(self, session: NightSession, event: Event, arrived: float) -> Reply | asyncio.Future[Reply]:
        payload_key = event.payload_key()
        stored = session.responses.get(event.seq)
        if stored is not None:
            if stored.payload_key != payload_key:
                return _error(ErrorCode.PAYLOAD_MISMATCH)
            return stored.status, stored.body
        waiting = session.outstanding.get(event.seq)
        if waiting is not None:
            if waiting.payload_key != payload_key:
                return _error(ErrorCode.PAYLOAD_MISMATCH)
            return waiting.future
        if event.seq < session.next_seq:
            return _error(ErrorCode.STALE_SEQ)
        if problem := self.validator.account_error(event, session.account_ids):
            return problem.status, problem.body()

        loop = asyncio.get_running_loop()
        item = PendingEvent(event, payload_key, loop.create_future(), arrived + self.response_deadline_seconds)
        item.deadline_timer = loop.call_at(item.deadline, self._expire, session, item)
        session.outstanding[event.seq] = item
        session.pending[event.seq] = item
        self._prewarm(event)
        return item.future

    def _prewarm(self, event: Event) -> None:
        if self.compiler is None or event.type not in RULESET_TYPES:
            return
        try:
            self.compiler.prewarm(self._ruleset(event))
        except Exception:
            logger.exception("Rule prewarm failed")

    @staticmethod
    def _ruleset(event: Event) -> Ruleset:
        source = event.data["config"]["rules"] if event.type is EventType.SESSION_START else event.data["rules"]
        return Ruleset.from_json(source)

    def _advance(self, session: NightSession, now: float) -> None:
        # Queue every contiguous event even while an earlier event is waiting on rules.
        while session.next_seq in session.pending:
            session.ready.append(session.pending.pop(session.next_seq))
            session.next_seq += 1
        if session.ready and session.worker is None:
            session.worker = self._spawn(self._drain(session))
        gap_seq = session.next_seq if session.pending else None
        if gap_seq == session.gap_seq:
            return
        if session.gap_timer is not None:
            session.gap_timer.cancel()
        session.gap_seq = gap_seq
        session.gap_timer = None
        if gap_seq is not None:
            deadline = now + session.config.gap_timeout_ms / 1000
            session.gap_timer = asyncio.get_running_loop().call_at(deadline, self._skip_gap, session, deadline)

    def _skip_gap(self, session: NightSession, deadline: float) -> None:
        timer = session.gap_timer
        if timer is None or timer.when() != deadline:
            return
        timer.cancel()
        session.gap_timer = None
        session.gap_seq = None
        session.next_seq = min(session.pending)
        self._advance(session, deadline)

    async def _drain(self, session: NightSession) -> None:
        try:
            while session.ready:
                item = session.ready.popleft()
                if not self._can_process(session, item):
                    continue
                try:
                    await self._process(session, item)
                except Exception:
                    logger.exception(
                        "Event processing failed",
                        extra={"fields": {"session_id": session.session_id, "seq": item.event.seq}},
                    )
                    self._resolve(session, item, (500, {"error": "INTERNAL"}))
                if session.ready:
                    await asyncio.sleep(0)
        finally:
            session.worker = None

    def _can_process(self, session: NightSession, item: PendingEvent) -> bool:
        if item.future.done():
            return False
        if asyncio.get_running_loop().time() >= item.deadline:
            self._expire(session, item)
            return False
        return True

    def _expire(self, session: NightSession, item: PendingEvent) -> None:
        if item.future.done():
            return
        if item.activation is not None:
            self._finish_pending_compile(session, item.activation)
            return
        logger.warning(
            "Event not answered in time",
            extra={"fields": {"session_id": session.session_id, "seq": item.event.seq}},
        )
        self._resolve(session, item, (503, {"error": "TIMEOUT"}))

    async def _process(self, session: NightSession, item: PendingEvent) -> None:
        event = item.event
        if event.type in RULESET_TYPES:
            ruleset = self._ruleset(event)
            self._record(session, event)
            self._start_ruleset(session, item, ruleset)
            return

        if event.is_money:
            response = self.bank.pre_rule_response(session, event)
            if response is None:
                live = await self._live_rules(session, item)
                if not self._can_process(session, item):
                    return
                response = self.bank.evaluate_money_out(
                    session, event, live, can_apply=lambda: self._can_process(session, item)
                )
                if response is None:
                    return
            self._record(session, event)
            self._resolve(session, item, (200, response.body()))
            return

        if event.type is EventType.ANALYST_VERDICT:
            self.bank.analyst_verdict(session, event)
        self._record(session, event)
        self._resolve(session, item, _ack())

    def _record(self, session: NightSession, event: Event) -> None:
        session.history.append(event)
        session.processed[event.seq] = event

    def _resolve(self, session: NightSession, item: PendingEvent, reply: Reply) -> None:
        if item.future.done():
            return
        if item.deadline_timer is not None:
            item.deadline_timer.cancel()
            item.deadline_timer = None
        session.responses[item.event.seq] = StoredResponse(item.payload_key, reply[0], reply[1])
        session.outstanding.pop(item.event.seq, None)
        item.future.set_result(reply)

    async def _live_rules(self, session: NightSession, item: PendingEvent) -> LiveRules:
        activation = session.rules
        assert activation is not None
        commit_margin = min(0.6, self.response_deadline_seconds / 4)
        compile_until = item.deadline - commit_margin
        while True:
            if not activation.result.done():
                try:
                    async with asyncio.timeout_at(compile_until):
                        await asyncio.shield(activation.result)
                except TimeoutError:
                    self._finish_pending_compile(session, activation)
            compiled = activation.result.result()
            if compiled is not None or activation.previous is None:
                return LiveRules(activation.ruleset, compiled)
            activation = activation.previous

    def _start_ruleset(self, session: NightSession, item: PendingEvent, ruleset: Ruleset) -> None:
        loop = asyncio.get_running_loop()
        activation = RuleActivation(item.event.seq, ruleset, session.rules, loop.create_future())
        item.activation = session.rules = activation
        if not ruleset.evaluation_order():
            self._settle_ruleset(
                session,
                activation,
                CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, ()),
            )
            return
        task = self._spawn(self._compile(ruleset))
        activation.task = task

        def complete(done: asyncio.Task[CompiledRuleset | None]) -> None:
            if not done.cancelled():
                self._settle_ruleset(session, activation, done.result())

        task.add_done_callback(complete)
        soft_deadline = item.deadline - self.response_deadline_seconds + self.compile_wait_seconds
        if soft_deadline < item.deadline:
            activation.soft_timer = loop.call_at(soft_deadline, self._try_provisional, session, activation)

    async def _compile(self, ruleset: Ruleset) -> CompiledRuleset | None:
        try:
            if self.compiler is None:
                raise RuntimeError("no rule compiler configured")
            return await self.compiler.compile(ruleset)
        except Exception as error:
            logger.warning(
                "Ruleset compilation failed",
                extra={"fields": {"version": ruleset.version, "error": f"{type(error).__name__}: {error}"}},
            )
            return None

    def _try_provisional(self, session: NightSession, activation: RuleActivation) -> None:
        if activation.result.done() or self.compiler is None:
            return
        try:
            draft = self.compiler.provisional(activation.ruleset)
        except Exception:
            logger.exception("Could not read provisional rules")
            return
        if draft is not None:
            self._settle_ruleset(session, activation, draft)

    def _finish_pending_compile(self, session: NightSession, activation: RuleActivation) -> None:
        if activation.result.done():
            return
        task = activation.task
        if task is not None and task.done() and not task.cancelled():
            self._settle_ruleset(session, activation, task.result())
        else:
            self._try_provisional(session, activation)
            if not activation.result.done():
                logger.warning(
                    "Ruleset unavailable at the deadline",
                    extra={"fields": {"session_id": session.session_id, "seq": activation.seq}},
                )
                self._settle_ruleset(session, activation, None)

    def _settle_ruleset(
        self, session: NightSession, activation: RuleActivation, compiled: CompiledRuleset | None
    ) -> None:
        if activation.result.done():
            return
        activation.result.set_result(compiled)
        if activation.soft_timer is not None:
            activation.soft_timer.cancel()
            activation.soft_timer = None
        if activation.task is not None and not activation.task.done():
            activation.task.cancel()
        activation.task = None
        reply = _ack() if compiled is not None else _error(ErrorCode.COMPILATION_FAILED)
        self._resolve(session, session.outstanding[activation.seq], reply)

    def _spawn(self, coroutine: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task
