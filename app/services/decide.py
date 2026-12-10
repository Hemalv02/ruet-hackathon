from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Protocol

from app.repositories.sessions import SessionRepository
from app.schemas.enums import ErrorCode, EventType
from app.schemas.errors import ContractError
from app.schemas.events import Event
from app.schemas.responses import ACK_BODY
from app.schemas.rules import CompiledRuleset, Ruleset
from app.schemas.session import (
    AccountState,
    CompileOutcome,
    LiveRules,
    NightSession,
    PendingEvent,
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
        arrived = time.monotonic()
        try:
            event = self.validator.parse(raw)
        except ContractError as error:
            return error.status, error.body()

        session = self.repository.get(event.session_id)
        if session is None:
            if event.type is not EventType.SESSION_START:
                return _error(ErrorCode.UNKNOWN_SESSION)
            session = self.repository.add(self._new_session(event))

        async with session.lock:
            admitted = self._admit(session, event, arrived)
            if not isinstance(admitted, asyncio.Future):
                return admitted
            if event.seq == session.next_seq:
                await self._drain(session)
            self._watch_gap(session)

        remaining = self.response_deadline_seconds - (time.monotonic() - arrived)
        try:
            return await asyncio.wait_for(asyncio.shield(admitted), max(0.05, remaining))
        except TimeoutError:
            logger.warning(
                "Event not answered in time",
                extra={"fields": {"session_id": event.session_id, "seq": event.seq}},
            )
            return 503, {"error": "TIMEOUT"}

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
        for waiting in (session.pending.get(event.seq), session.resolving.get(event.seq)):
            if waiting is not None:
                if waiting.payload_key != payload_key:
                    return _error(ErrorCode.PAYLOAD_MISMATCH)
                return waiting.future
        if event.seq < session.next_seq or event.seq in session.given_up:
            return _error(ErrorCode.STALE_SEQ)
        if problem := self.validator.account_error(event, session.account_ids):
            return problem.status, problem.body()

        future: asyncio.Future[Reply] = asyncio.get_running_loop().create_future()
        session.pending[event.seq] = PendingEvent(event, payload_key, future, arrived)
        self._prewarm(event)
        return future

    def _prewarm(self, event: Event) -> None:
        if self.compiler is None or event.type not in (EventType.SESSION_START, EventType.RULES_UPDATE):
            return
        source = event.data["config"]["rules"] if event.type is EventType.SESSION_START else event.data["rules"]
        try:
            self.compiler.prewarm(Ruleset.from_json(source))
        except Exception:
            logger.exception("Rule prewarm failed")

    async def _drain(self, session: NightSession) -> None:
        while session.next_seq in session.pending:
            item = session.pending.pop(session.next_seq)
            session.next_seq += 1
            try:
                await self._process(session, item)
            except Exception:
                logger.exception(
                    "Event processing failed",
                    extra={"fields": {"session_id": session.session_id, "seq": item.event.seq}},
                )
                if not item.future.done():
                    self._resolve(session, item, (500, {"error": "INTERNAL"}), store=False)
        session.gap_started = time.monotonic() if session.pending else None

    def _watch_gap(self, session: NightSession) -> None:
        if not session.pending:
            session.gap_started = None
            return
        if session.gap_started is None:
            session.gap_started = time.monotonic()
        if session.gap_timer is None or session.gap_timer.done():
            session.gap_timer = self._spawn(self._gap_loop(session))

    async def _gap_loop(self, session: NightSession) -> None:
        timeout = session.config.gap_timeout_ms / 1000
        while True:
            async with session.lock:
                if not session.pending or session.gap_started is None:
                    session.gap_started = None
                    return
                wait = session.gap_started + timeout - time.monotonic()
                if wait <= 0:
                    first = min(session.pending)
                    for seq in range(session.next_seq, first):
                        session.given_up.add(seq)
                    session.next_seq = max(session.next_seq, first)
                    await self._drain(session)
                    continue
            await asyncio.sleep(wait)

    async def _process(self, session: NightSession, item: PendingEvent) -> None:
        event = item.event
        if event.type in (EventType.SESSION_START, EventType.RULES_UPDATE):
            source = event.data["config"]["rules"] if event.type is EventType.SESSION_START else event.data["rules"]
            previous = session.rules
            ruleset = Ruleset.from_json(source)
            task = self._spawn(self._compile(ruleset, previous))
            session.rules = task
            session.compiling = ruleset
            task.add_done_callback(lambda done: self._remember_live(session, done))
            self._record(session, event)
            session.resolving[event.seq] = item
            self._spawn(self._answer_ruleset(session, item, task))
            return

        if event.is_money:
            live = await self._live_rules(session, item)
            response = self.bank.money_event(session, event, live)
            self._record(session, event)
            self._resolve(session, item, (200, response.body()))
            return

        if event.type is EventType.ANALYST_VERDICT:
            self.bank.analyst_verdict(session, event)
        self._record(session, event)
        self._resolve(session, item, _ack())

    def _remember_live(self, session: NightSession, done: asyncio.Task[CompileOutcome]) -> None:
        if not done.cancelled() and done.exception() is None:
            session.last_live = done.result().live

    def _record(self, session: NightSession, event: Event) -> None:
        session.history.append(event)
        session.processed[event.seq] = event

    def _resolve(self, session: NightSession, item: PendingEvent, reply: Reply, store: bool = True) -> None:
        if store:
            session.responses[item.event.seq] = StoredResponse(item.payload_key, reply[0], reply[1])
        session.resolving.pop(item.event.seq, None)
        if not item.future.done():
            item.future.set_result(reply)

    async def _live_rules(self, session: NightSession, item: PendingEvent) -> LiveRules:
        assert session.rules is not None
        budget = self.response_deadline_seconds - 0.6 - (time.monotonic() - item.arrived)
        try:
            outcome = await asyncio.wait_for(asyncio.shield(session.rules), max(0.0, budget))
            return outcome.live
        except TimeoutError:
            pass
        ruleset = session.compiling
        draft = self.compiler.provisional(ruleset) if self.compiler is not None and ruleset is not None else None
        logger.warning(
            "Rules still compiling at the event deadline",
            extra={"fields": {"session_id": session.session_id, "seq": item.event.seq, "provisional": draft is not None}},
        )
        if draft is not None:
            return LiveRules(ruleset, draft)
        return session.last_live or LiveRules(ruleset, None)

    async def _compile(self, ruleset: Ruleset, previous: asyncio.Task[CompileOutcome] | None) -> CompileOutcome:
        try:
            if self.compiler is None:
                raise RuntimeError("no rule compiler configured")
            compiled = await self.compiler.compile(ruleset)
            return CompileOutcome(LiveRules(ruleset, compiled), ok=True)
        except Exception as error:
            logger.warning(
                "Ruleset compilation failed",
                extra={"fields": {"version": ruleset.version, "error": f"{type(error).__name__}: {error}"}},
            )
            if previous is None:
                return CompileOutcome(LiveRules(ruleset, None), ok=False)
            prior = await asyncio.shield(previous)
            return CompileOutcome(prior.live, ok=False)

    async def _answer_ruleset(
        self, session: NightSession, item: PendingEvent, task: asyncio.Task[CompileOutcome]
    ) -> None:
        budget = self.compile_wait_seconds - (time.monotonic() - item.arrived)
        reply: Reply = _ack()
        try:
            outcome = await asyncio.wait_for(asyncio.shield(task), max(0.0, budget))
            if not outcome.ok:
                reply = _error(ErrorCode.COMPILATION_FAILED)
        except TimeoutError:
            logger.warning(
                "Ruleset still compiling; answered ACK",
                extra={"fields": {"session_id": session.session_id, "seq": item.event.seq}},
            )
        self._resolve(session, item, reply)

    def _spawn(self, coroutine: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task
