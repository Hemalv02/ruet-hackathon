import asyncio
import copy
import time
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.repositories.sessions import InMemorySessionRepository
from app.schemas.events import Event
from app.schemas.rules import CompiledRuleset, Ruleset, parse_compiled_rule
from app.schemas.session import NightSession
from app.services.bank import BankService
from app.services.decide import DecideService
from app.services.facts import FactService
from app.services.rule_engine import RuleEngine
from app.services.validation import EventValidator
from tests.test_contract import EVENTS, VALID_OF_EACH_TYPE, encode


class ControlledCompiler:
    def __init__(self, waiting: tuple[str, ...] = (), failing: tuple[str, ...] = ()) -> None:
        self.waiting = {version: asyncio.Event() for version in waiting}
        self.failing = set(failing)
        self.started: asyncio.Queue[str] = asyncio.Queue()

    def prewarm(self, ruleset: Ruleset) -> None:
        pass

    def provisional(self, ruleset: Ruleset) -> CompiledRuleset | None:
        return None

    async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
        self.started.put_nowait(ruleset.version)
        if ruleset.version in self.waiting:
            await self.waiting[ruleset.version].wait()
        if ruleset.version in self.failing:
            raise RuntimeError("test compile fails")
        return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, ())


def service(
    compiler: ControlledCompiler | None = None, *, deadline: float = 0.9, bank: BankService | None = None
) -> DecideService:
    return DecideService(
        InMemorySessionRepository(),
        EventValidator(),
        bank or BankService(FactService(), RuleEngine()),
        compiler=compiler,
        compile_wait_seconds=0.04,
        response_deadline_seconds=deadline,
    )


def rules(version: str, default: str, enabled: bool | None) -> dict[str, Any]:
    return {
        "version": version,
        "default": {"decision": default, "reason": "NONE"},
        "rules": [] if enabled is None else [{"id": "R", "priority": 1, "enabled": enabled, "text": "test rule"}],
    }


def event(seq: int, event_type: str, **fields: Any) -> bytes:
    data = copy.deepcopy(EVENTS[1] if event_type == "SESSION_START" else VALID_OF_EACH_TYPE[event_type])
    ts = datetime.fromisoformat(EVENTS[1]["ts"]) + timedelta(seconds=seq)
    return encode({**data, "seq": seq, "ts": ts.isoformat(), "received_at": ts.isoformat(), **fields})


def start(*, gap_ms: int = 50, enabled: bool | None = None, default: str = "APPROVE") -> bytes:
    config = {**EVENTS[1]["config"], "gap_timeout_ms": gap_ms, "rules": rules("R1", default, enabled)}
    return event(1, "SESSION_START", config=config)


def update(seq: int, version: str, default: str = "APPROVE") -> bytes:
    return event(seq, "RULES_UPDATE", rules=rules(version, default, True))


def session_of(decide: DecideService) -> NightSession:
    session = decide.repository.get(EVENTS[1]["session_id"])
    assert session is not None
    return session


def test_multiple_gaps_expire_independently_of_the_worker() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",))
        decide = service(compiler)
        assert (await decide.handle(start(gap_ms=30)))[0] == 200
        replacement = asyncio.create_task(decide.handle(update(2, "R2")))
        assert await compiler.started.get() == "R2"
        fourth = asyncio.create_task(decide.handle(event(4, "TRANSFER")))
        sixth = asyncio.create_task(decide.handle(event(6, "TRANSFER")))
        await asyncio.sleep(0.1)
        assert not fourth.done()
        late = await asyncio.wait_for(decide.handle(event(5, "LOGIN")), 0.15)
        assert late == (409, {"error": "STALE_SEQ"})
        compiler.waiting["R2"].set()
        replies = await asyncio.gather(replacement, fourth, sixth)
        assert [status for status, _ in replies] == [200, 200, 200]
        assert [body["balance_after"] for _, body in replies[1:]] == [65000, 50000]

    asyncio.run(run())


def test_timed_out_delivery_has_no_history_or_money_effect_and_replays() -> None:
    async def run() -> None:
        decide = service(deadline=0.05)
        assert (await decide.handle(start(gap_ms=125)))[0] == 200
        transfer = event(3, "TRANSFER")
        first = await decide.handle(transfer)
        assert first == (503, {"error": "TIMEOUT"})
        assert await decide.handle(transfer) == first
        await asyncio.sleep(0.12)
        assert await decide.handle(transfer) == first
        next_reply = await decide.handle(event(4, "TRANSFER"))
        assert next_reply[1]["balance_after"] == 65000
        assert 3 not in session_of(decide).processed

    asyncio.run(run())


def test_money_checks_that_bypass_rules_do_not_wait_for_the_compiler() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",))
        decide = service(compiler)
        assert (await decide.handle(start()))[0] == 200
        replacement = asyncio.create_task(decide.handle(update(2, "R2")))
        assert await compiler.started.get() == "R2"
        credit = await asyncio.wait_for(decide.handle(event(3, "SALARY_CREDIT", amount=2000)), 0.15)
        assert credit[1]["balance_after"] == 82000
        decline = await asyncio.wait_for(decide.handle(event(4, "TRANSFER", amount=83000)), 0.15)
        assert decline[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert not replacement.done()
        compiler.waiting["R2"].set()
        assert (await replacement)[0] == 200

    asyncio.run(run())


def test_failed_update_is_answered_while_its_predecessor_compiles() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",), failing=("R3",))
        decide = service(compiler)
        assert (await decide.handle(start()))[0] == 200
        prior = asyncio.create_task(decide.handle(update(2, "R2", "HOLD")))
        assert await compiler.started.get() == "R2"
        bad_update = update(3, "R3", "DECLINE")
        failure = await asyncio.wait_for(decide.handle(bad_update), 0.15)
        assert failure == (422, {"error": "COMPILATION_FAILED"})
        assert await decide.handle(bad_update) == failure
        assert not prior.done()
        compiler.waiting["R2"].set()
        assert (await prior)[0] == 200
        assert (await decide.handle(event(4, "TRANSFER")))[1]["decision"] == "HOLD"

    asyncio.run(run())


def test_fallback_uses_latest_success_by_sequence() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2", "R4"))
        decide = service(compiler, deadline=0.35)
        assert (await decide.handle(start()))[0] == 200
        older = asyncio.create_task(decide.handle(update(2, "R2", "HOLD")))
        assert await compiler.started.get() == "R2"
        assert (await decide.handle(update(3, "R3", "DECLINE")))[0] == 200
        assert await compiler.started.get() == "R3"
        compiler.waiting["R2"].set()
        assert (await older)[0] == 200

        pending = update(4, "R4")
        newer = asyncio.create_task(decide.handle(pending))
        assert await compiler.started.get() == "R4"
        assert (await decide.handle(event(5, "TRANSFER")))[1]["decision"] == "DECLINE"
        assert await newer == (422, {"error": "COMPILATION_FAILED"})
        compiler.waiting["R4"].set()
        assert await decide.handle(pending) == (422, {"error": "COMPILATION_FAILED"})
        assert (await decide.handle(event(6, "TRANSFER")))[1]["decision"] == "DECLINE"

    asyncio.run(run())


def test_cancelled_caller_does_not_cancel_processing_or_duplicate() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",))
        decide = service(compiler)
        assert (await decide.handle(start()))[0] == 200
        replacement = asyncio.create_task(decide.handle(update(2, "R2")))
        assert await compiler.started.get() == "R2"
        payment = event(3, "TRANSFER")
        original = asyncio.create_task(decide.handle(payment))
        await asyncio.sleep(0)
        original.cancel()
        with pytest.raises(asyncio.CancelledError):
            await original
        duplicate = asyncio.create_task(decide.handle(payment))
        compiler.waiting["R2"].set()
        assert (await replacement)[0] == 200
        expected = await duplicate
        assert expected[1]["balance_after"] == 65000
        assert await decide.handle(payment) == expected
        assert session_of(decide).accounts["A-113"].available == 65000

    asyncio.run(run())


def test_disabled_rules_need_no_compiler() -> None:
    async def run() -> None:
        decide = service()
        assert (await decide.handle(start(enabled=False, default="HOLD")))[0] == 200
        reply = await decide.handle(event(2, "TRANSFER"))
        assert reply[1]["decision"] == "HOLD"
        assert reply[1]["matched_rules"] == []

    asyncio.run(run())


def test_expired_rule_evaluation_cannot_commit_a_debit() -> None:
    class SlowFacts(FactService):
        def value(self, name: str, event: Event, session: NightSession) -> Any:
            time.sleep(0.075)
            return super().value(name, event, session)

    class SlowRuleCompiler(ControlledCompiler):
        async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
            rule = parse_compiled_rule(
                {
                    "id": "R",
                    "when": {"fact": "account.balance", "op": "gt", "value": 0},
                    "then": {"decision": "APPROVE", "reason": "NONE"},
                    "stop": False,
                }
            )
            return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, (rule,))

    async def run() -> None:
        bank = BankService(SlowFacts(), RuleEngine())
        decide = service(SlowRuleCompiler(), deadline=0.05, bank=bank)
        assert (await decide.handle(start(enabled=True)))[0] == 200
        payment = event(2, "TRANSFER")
        reply = await decide.handle(payment)
        assert reply == (503, {"error": "TIMEOUT"})
        assert await decide.handle(payment) == reply
        assert session_of(decide).accounts["A-113"].available == 80000
        assert 2 not in session_of(decide).processed

    asyncio.run(run())
