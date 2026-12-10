from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from app.repositories.sessions import SessionCapacityError, SessionPersistenceError, SessionRepository
from app.schemas.enums import RULESET_TYPES, ErrorCode, EventType
from app.schemas.errors import ContractError
from app.schemas.events import Event
from app.schemas.responses import ACK_BODY, DecideResponse, encode_http_body
from app.schemas.rules import CompiledRuleset, Ruleset
from app.schemas.session import AccountState, LiveRules, NightSession, PendingEvent, SessionConfig, StoredResponse
from app.services.bank import BankService
from app.services.validation import EventValidator

logger = logging.getLogger(__name__)

Reply = tuple[int, dict[str, Any]]
TIMEOUT: Reply = (503, {"error": "TIMEOUT"})
STORAGE_UNAVAILABLE: Reply = (503, {"error": "STORAGE_UNAVAILABLE"})


class RuleCompiler(Protocol):
    async def compile(self, ruleset: Ruleset) -> CompiledRuleset: ...

    def prewarm(self, ruleset: Ruleset) -> None: ...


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
        max_events_per_session: int = 25000,
    ) -> None:
        self.repository = repository
        self.validator = validator
        self.bank = bank
        self.compiler = compiler
        self.compile_wait_seconds = compile_wait_seconds
        self.response_deadline_seconds = response_deadline_seconds
        self.max_events_per_session = max_events_per_session
        self._workers: set[asyncio.Task[None]] = set()
        self._closed = False

    async def handle(self, raw: bytes, *, arrived: float | None = None) -> Reply:
        if self._closed:
            return STORAGE_UNAVAILABLE
        loop = asyncio.get_running_loop()
        received = loop.time()
        if arrived is None:
            arrived = received
        try:
            event = self.validator.parse(raw)
            payload_key = event.payload_key()
        except ContractError as error:
            return error.status, error.body()
        except UnicodeEncodeError:
            return _error(ErrorCode.INVALID_FIELD)

        if loop.time() >= arrived + self.response_deadline_seconds:
            return TIMEOUT
        try:
            session = self.repository.get(event.session_id, response_seq=event.seq)
            if session is None:
                if event.type is not EventType.SESSION_START:
                    return _error(ErrorCode.UNKNOWN_SESSION)
                session = self.repository.add(self._new_session(event))
        except SessionCapacityError:
            return 503, {"error": "SESSION_CAPACITY_EXCEEDED"}
        except SessionPersistenceError:
            logger.exception("Could not load night")
            return STORAGE_UNAVAILABLE

        while session.gap_timer is not None and session.gap_timer.when() <= received:
            self._skip_gap(session, session.gap_timer.when())
        admitted = self._admit(session, event, payload_key, arrived, received)
        if not isinstance(admitted, asyncio.Future):
            return admitted
        self._advance(session)
        return await asyncio.shield(admitted)

    def _new_session(self, event: Event) -> NightSession:
        config = event.data["config"]
        return NightSession(
            session_id=event.session_id,
            config=SessionConfig.from_json(config),
            accounts={
                account["account_id"]: AccountState(account["account_id"], account["customer_id"], account["balance"])
                for account in config["accounts"]
            },
        )

    def _admit(
        self, session: NightSession, event: Event, payload_key: str, arrived: float, received: float
    ) -> Reply | asyncio.Future[Reply]:
        if problem := self.validator.account_error(event, session.accounts):
            return problem.status, problem.body()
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
        if session.closed_seq is not None and event.seq > session.closed_seq:
            return _error(ErrorCode.INVALID_FIELD)
        if event.seq < session.next_seq:
            return _error(ErrorCode.STALE_SEQ)
        if (
            len(session.responses) + len(session.outstanding) >= self.max_events_per_session
            and event.type is not EventType.SESSION_END
        ):
            return 503, {"error": "EVENT_CAPACITY_EXCEEDED"}

        loop = asyncio.get_running_loop()
        item = PendingEvent(
            event, payload_key, loop.create_future(), arrived, received, arrived + self.response_deadline_seconds
        )
        item.deadline_timer = loop.call_at(item.deadline, self._expire, session, item)
        session.outstanding[event.seq] = item
        session.pending[event.seq] = item
        if self.compiler is not None and event.type in RULESET_TYPES:
            try:
                self.compiler.prewarm(self._ruleset(event))
            except Exception:
                logger.exception("Rule prewarm failed")
        return item.future

    @staticmethod
    def _ruleset(event: Event) -> Ruleset:
        source = event.data["config"]["rules"] if event.type is EventType.SESSION_START else event.data["rules"]
        return Ruleset.from_json(source)

    def _advance(self, session: NightSession) -> None:
        while True:
            if session.next_seq in session.pending:
                session.ready.append(session.pending.pop(session.next_seq))
            elif session.next_seq not in session.responses:
                break
            session.next_seq += 1
        if session.ready and session.worker is None:
            session.worker = asyncio.create_task(self._drain(session))
            self._workers.add(session.worker)
            session.worker.add_done_callback(self._workers.discard)

        timer = session.gap_timer
        if not session.pending:
            if timer is not None:
                timer.cancel()
            session.gap_timer = None
            return

        # Every buffered event is evidence that all preceding missing numbers have a gap.
        deadline = min(item.received for item in session.pending.values()) + session.config.gap_timeout_ms / 1000
        if timer is not None:
            if timer.when() == deadline:
                return
            timer.cancel()
        session.gap_timer = asyncio.get_running_loop().call_at(deadline, self._skip_gap, session, deadline)

    def _skip_gap(self, session: NightSession, deadline: float) -> None:
        timer = session.gap_timer
        if self._closed or timer is None or timer.when() != deadline:
            return
        timer.cancel()
        session.gap_timer = None
        session.next_seq = min(session.pending)
        self._advance(session)

    async def _drain(self, session: NightSession) -> None:
        try:
            while session.ready:
                item = session.ready.popleft()
                if self._can_process(session, item):
                    try:
                        previous_seq = item.event.seq - 1
                        if session.committed_seq and previous_seq > session.committed_seq:
                            self.repository.advance_watermark(session, previous_seq)
                            session.committed_seq = previous_seq
                        await self._process(session, item)
                    except SessionPersistenceError:
                        logger.exception("Could not commit event", extra={"fields": {"seq": item.event.seq}})
                        self._storage_failure(session, item)
                    except Exception:
                        logger.exception("Event processing failed", extra={"fields": {"seq": item.event.seq}})
                        if self._can_process(session, item):
                            item.failed = True
                            self._store_failure(session, item, (500, {"error": "INTERNAL"}), ordered=True)
                if item.failed:
                    self._record_failed(session, item)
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
        if not self._closed and not item.future.done():
            logger.warning(
                "Event not answered in time",
                extra={"fields": {"session_id": session.session_id, "seq": item.event.seq}},
            )
            item.failed = True
            self._store_failure(session, item, TIMEOUT)

    def _record_failed(self, session: NightSession, item: PendingEvent) -> None:
        item.failed = False
        event = item.event
        if session.committed_seq == 0 or event.seq in session.processed or event.type in RULESET_TYPES:
            return
        if session.responses.get(event.seq) is None:
            return
        watermark = max(session.committed_seq, event.seq)
        try:
            self.repository.record_history(session, event, watermark)
            session.committed_seq = watermark
        except SessionPersistenceError:
            logger.exception("Could not record a failed event in history", extra={"fields": {"seq": event.seq}})
        session.history.append(event)
        session.processed[event.seq] = event

    async def _process(self, session: NightSession, item: PendingEvent) -> None:
        event = item.event
        rules = None
        money = None
        if event.type in RULESET_TYPES:
            ruleset = self._ruleset(event)
            compiled = await self._compile(ruleset, item)
            if compiled is not None or event.type is EventType.SESSION_START:
                rules = LiveRules(ruleset, compiled)
            reply = _ack() if compiled is not None else _error(ErrorCode.COMPILATION_FAILED)
        elif event.is_money:
            money = self.bank.pre_rule_response(session, event)
            if money is None:
                assert session.rules is not None
                money = self.bank.evaluate_money_out(session, event, session.rules)
            reply = (200, money.body())
        else:
            reply = _ack()

        # Validate the actual wire serialization before committing the journal or changing balances.
        encode_http_body(reply[1])
        if not self._can_process(session, item):
            return
        self._commit(session, item, reply, processed=True, watermark=event.seq, rules=rules, money=money)

    async def _compile(self, ruleset: Ruleset, item: PendingEvent) -> CompiledRuleset | None:
        if not ruleset.evaluation_order():
            return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, ())
        if self.compiler is None:
            return None
        margin = min(0.25, self.response_deadline_seconds / 4)
        deadline = min(item.arrived + self.compile_wait_seconds, item.deadline - margin)
        loop = asyncio.get_running_loop()
        if loop.time() >= deadline:
            return None
        try:
            async with asyncio.timeout_at(deadline):
                compile_until = getattr(self.compiler, "compile_until", None)
                if compile_until is None:
                    compiled = await self.compiler.compile(ruleset)
                else:
                    compiled = await compile_until(ruleset, deadline)
            if loop.time() < deadline:
                return compiled
        except TimeoutError:
            pass
        except Exception as error:
            logger.warning("Ruleset compilation failed", extra={"fields": {"error_type": type(error).__name__}})
            return None
        logger.warning("Ruleset compilation exceeded its reply budget")
        return None

    def _commit(
        self,
        session: NightSession,
        item: PendingEvent,
        reply: Reply,
        *,
        processed: bool,
        watermark: int,
        rules: LiveRules | None = None,
        money: DecideResponse | None = None,
    ) -> None:
        event = item.event
        stored = StoredResponse(item.payload_key, reply[0], reply[1])
        self.repository.commit(session, event, stored, processed=processed, rules=rules, committed_seq=watermark)
        session.committed_seq = watermark
        if processed:
            if rules is not None:
                session.rules = rules
            if money is not None:
                assert money.balance_after is not None
                self.bank.apply_money_response(session, event, money.decision, money.balance_after, bool(money.actions))
            if event.type is EventType.ANALYST_VERDICT:
                self.bank.analyst_verdict(session, event)
            session.history.append(event)
            session.processed[event.seq] = event
            if event.type is EventType.SESSION_END:
                session.closed_seq = event.seq
        self._finish(session, item, reply, stored)
        if session.closed_seq is not None:
            self._clear_queue(session, _error(ErrorCode.INVALID_FIELD))

    def _store_failure(self, session: NightSession, item: PendingEvent, reply: Reply, *, ordered: bool = False) -> None:
        if session.committed_seq == 0:
            self._finish(session, item, reply)
            if item.event.type is EventType.SESSION_START:
                self._clear_queue(session, reply)
                self.repository.discard(session)
            return
        try:
            watermark = item.event.seq if ordered else session.committed_seq
            self._commit(session, item, reply, processed=False, watermark=watermark)
        except SessionPersistenceError:
            logger.exception("Could not commit event failure", extra={"fields": {"seq": item.event.seq}})
            self._storage_failure(session, item)

    def _storage_failure(self, session: NightSession, item: PendingEvent) -> None:
        if session.committed_seq == 0 and item.event.type is EventType.SESSION_START:
            self._finish(session, item, STORAGE_UNAVAILABLE)
            self._clear_queue(session, STORAGE_UNAVAILABLE)
            self.repository.discard(session)
            return
        stored = StoredResponse(item.payload_key, STORAGE_UNAVAILABLE[0], STORAGE_UNAVAILABLE[1])
        self._finish(session, item, STORAGE_UNAVAILABLE, stored)

    @staticmethod
    def _finish(session: NightSession, item: PendingEvent, reply: Reply, stored: StoredResponse | None = None) -> None:
        if item.deadline_timer is not None:
            item.deadline_timer.cancel()
            item.deadline_timer = None
        if stored is not None:
            session.responses[item.event.seq] = stored
        session.outstanding.pop(item.event.seq, None)
        item.future.set_result(reply)

    def _clear_queue(self, session: NightSession, reply: Reply) -> None:
        if session.gap_timer is not None:
            session.gap_timer.cancel()
            session.gap_timer = None
        session.pending.clear()
        session.ready.clear()
        for queued in list(session.outstanding.values()):
            self._finish(session, queued, reply)

    async def close(self) -> None:
        self._closed = True
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self.repository.close()
