import asyncio
import copy
import time
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from app.repositories.sessions import InMemorySessionRepository, SessionPersistenceError
from app.schemas.events import Event
from app.schemas.responses import DecideResponse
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

    async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
        self.started.put_nowait(ruleset.version)
        if ruleset.version in self.waiting:
            await self.waiting[ruleset.version].wait()
        if ruleset.version in self.failing:
            raise RuntimeError("test compile fails")
        return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, ())


def service(
    compiler: ControlledCompiler | None = None,
    *,
    deadline: float = 0.9,
    compile_wait: float = 0.25,
    bank: BankService | None = None,
    repo: InMemorySessionRepository | None = None,
) -> DecideService:
    return DecideService(
        repo if repo is not None else InMemorySessionRepository(),
        EventValidator(),
        bank or BankService(FactService(), RuleEngine()),
        compiler=compiler,
        compile_wait_seconds=compile_wait,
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


ACK = (200, {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []})
COMPILATION_FAILED = (422, {"error": "COMPILATION_FAILED"})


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


def test_timed_out_delivery_joins_history_without_money_effect_and_replays() -> None:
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
        night = session_of(decide)
        assert 3 in night.processed
        assert [item.seq for item in night.history.for_key("account_id", "A-113")] == [3, 4]
        assert 3 not in night.decisions

    asyncio.run(run())


def test_pending_update_blocks_later_money_in_its_night_only() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",))
        decide = service(compiler)
        assert await decide.handle(start()) == ACK
        replacement = asyncio.create_task(decide.handle(update(2, "R2", "DECLINE")))
        assert await compiler.started.get() == "R2"
        credit = asyncio.create_task(decide.handle(event(3, "SALARY_CREDIT", amount=2000)))
        transfer = asyncio.create_task(decide.handle(event(4, "TRANSFER")))
        assert (
            await decide.handle(event(1, "SESSION_START", session_id="other", config={
                **EVENTS[1]["config"], "rules": rules("T1", "APPROVE", None),
            }))
        ) == ACK
        assert (await decide.handle(event(2, "TRANSFER", session_id="other")))[1]["decision"] == "APPROVE"
        assert not credit.done()
        assert not transfer.done()
        compiler.waiting["R2"].set()
        assert await replacement == ACK
        assert (await credit)[1]["balance_after"] == 82000
        payment = (await transfer)[1]
        assert (payment["decision"], payment["balance_after"]) == ("DECLINE", 82000)

    asyncio.run(run())


def test_failed_update_keeps_latest_success_in_sequence_order() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R2",), failing=("R3",))
        decide = service(compiler)
        assert await decide.handle(start()) == ACK
        prior = asyncio.create_task(decide.handle(update(2, "R2", "HOLD")))
        assert await compiler.started.get() == "R2"
        payload = update(3, "R3", "DECLINE")
        failed = asyncio.create_task(decide.handle(payload))
        payment = asyncio.create_task(decide.handle(event(4, "TRANSFER")))
        await asyncio.sleep(0)
        assert not failed.done()
        assert not payment.done()
        compiler.waiting["R2"].set()
        assert await prior == ACK
        assert await failed == COMPILATION_FAILED
        assert await decide.handle(payload) == COMPILATION_FAILED
        assert (await payment)[1]["decision"] == "HOLD"

    asyncio.run(run())


def test_multiple_observed_gaps_share_their_original_wait() -> None:
    async def run() -> None:
        decide = service(deadline=0.35)
        assert await decide.handle(start(gap_ms=100)) == ACK
        replies = await asyncio.gather(*(decide.handle(event(seq, "TRANSFER", amount=100)) for seq in (3, 5, 7, 9, 11)))
        assert [status for status, _ in replies] == [200] * 5
        assert [body["balance_after"] for _, body in replies] == [79900, 79800, 79700, 79600, 79500]
        for skipped in (2, 4, 6, 8, 10):
            assert await decide.handle(event(skipped, "LOGIN")) == (409, {"error": "STALE_SEQ"})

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
        assert 2 in session_of(decide).processed
        assert 2 not in session_of(decide).decisions

    asyncio.run(run())


def test_start_compile_timeout_is_replayed_and_uses_only_the_starting_default() -> None:
    async def run() -> None:
        compiler = ControlledCompiler(waiting=("R1",))
        decide = service(compiler, compile_wait=0.03)
        payload = start(enabled=True, default="HOLD")
        assert await decide.handle(payload) == COMPILATION_FAILED
        compiler.waiting["R1"].set()
        await asyncio.sleep(0)
        assert await decide.handle(payload) == COMPILATION_FAILED
        reply = (await decide.handle(event(2, "TRANSFER")))[1]
        assert reply["decision"] == "HOLD"
        assert reply["facts"] == {}
        live = session_of(decide).rules
        assert live is not None and live.compiled is None

    asyncio.run(run())


def test_late_provider_result_cannot_activate_a_failed_update() -> None:
    class ProviderCompiler(ControlledCompiler):
        def __init__(self) -> None:
            super().__init__()
            self.provider_reply = asyncio.get_running_loop().create_future()

        async def compile(self, ruleset: Ruleset) -> CompiledRuleset:
            self.started.put_nowait(ruleset.version)
            await asyncio.shield(self.provider_reply)
            return CompiledRuleset(ruleset.version, ruleset.default_decision, ruleset.default_reason, ())

    async def run() -> None:
        compiler = ProviderCompiler()
        decide = service(compiler, compile_wait=0.04)
        assert await decide.handle(start()) == ACK
        payload = update(2, "R2", "DECLINE")
        replacement = asyncio.create_task(decide.handle(payload))
        assert await compiler.started.get() == "R2"
        payment = asyncio.create_task(decide.handle(event(3, "TRANSFER")))
        assert await replacement == COMPILATION_FAILED
        assert (await payment)[1]["decision"] == "APPROVE"
        compiler.provider_reply.set_result(None)
        await asyncio.sleep(0)
        assert await decide.handle(payload) == COMPILATION_FAILED
        assert (await decide.handle(event(4, "TRANSFER")))[1]["decision"] == "APPROVE"
        assert await decide.handle(update(5, "R3", "DECLINE")) == ACK
        assert (await decide.handle(event(6, "TRANSFER")))[1]["decision"] == "DECLINE"

    asyncio.run(run())


def test_failed_response_serialization_changes_no_money_but_joins_history() -> None:
    async def run() -> None:
        decide = service()
        assert await decide.handle(start()) == ACK
        payload = event(2, "TRANSFER")
        with patch.object(DecideResponse, "body", side_effect=ValueError("response encoding failed")):
            assert await decide.handle(payload) == (500, {"error": "INTERNAL"})
        assert await decide.handle(payload) == (500, {"error": "INTERNAL"})
        night = session_of(decide)
        assert night.accounts["A-113"].available == 80000
        assert 2 in night.processed
        assert 2 not in night.decisions
        assert (await decide.handle(event(3, "TRANSFER")))[1]["balance_after"] == 65000

    asyncio.run(run())


def test_failed_durable_commit_changes_no_money_or_history() -> None:
    class FailingLedger(InMemorySessionRepository):
        def commit(self, session: NightSession, event: Event, *args: Any, **kwargs: Any) -> None:
            if event.seq == 2:
                raise SessionPersistenceError("controlled journal failure")
            super().commit(session, event, *args, **kwargs)

    async def run() -> None:
        decide = service(repo=FailingLedger())
        assert await decide.handle(start()) == ACK
        assert await decide.handle(event(2, "TRANSFER")) == (503, {"error": "STORAGE_UNAVAILABLE"})
        assert session_of(decide).accounts["A-113"].available == 80000
        assert 2 not in session_of(decide).processed
        assert (await decide.handle(event(3, "TRANSFER")))[1]["balance_after"] == 65000

    asyncio.run(run())


def test_session_boundaries_and_account_errors_are_non_consuming() -> None:
    async def run() -> None:
        decide = service()
        invalid = (400, {"error": "INVALID_FIELD"})
        assert await decide.handle(event(2, "SESSION_START")) == invalid
        assert await decide.handle(start()) == ACK
        valid = event(2, "TRANSFER")
        wrong_owner = {**VALID_OF_EACH_TYPE["TRANSFER"]["customer"], "id": "C-other"}
        assert await decide.handle(event(2, "TRANSFER", customer=wrong_owner)) == invalid
        payee = {**VALID_OF_EACH_TYPE["TRANSFER"]["counterparty"], "account_id": "A-113"}
        assert await decide.handle(event(2, "TRANSFER", rail="INTERNAL", counterparty=payee)) == invalid
        assert await decide.handle(event(2, "TRANSFER", memo=chr(0xd800))) == invalid
        reply = await decide.handle(valid)
        assert reply[1]["balance_after"] == 65000
        later = asyncio.create_task(decide.handle(event(4, "TRANSFER")))
        await asyncio.sleep(0)
        assert await decide.handle(event(3, "SESSION_END")) == ACK
        assert await later == invalid
        assert await decide.handle(event(4, "TRANSFER")) == invalid
        assert await decide.handle(valid) == reply
        assert session_of(decide).accounts["A-113"].available == 65000

    asyncio.run(run())


def _failed_logins(decide: DecideService, seq: int) -> Any:
    night = session_of(decide)
    transfer = EventValidator().validate(
        {**copy.deepcopy(VALID_OF_EACH_TYPE["TRANSFER"]), "seq": seq,
         "ts": (datetime.fromisoformat(EVENTS[1]["ts"]) + timedelta(seconds=seq)).isoformat(),
         "received_at": (datetime.fromisoformat(EVENTS[1]["ts"]) + timedelta(seconds=seq)).isoformat()}
    )
    return FactService().value("f.failed_logins_45m", transfer, night)


def test_timed_out_login_still_counts_for_later_features() -> None:
    async def run() -> None:
        decide = service(deadline=0.05)
        assert (await decide.handle(start(gap_ms=125)))[0] == 200
        login = event(3, "LOGIN", success=False)
        assert await decide.handle(login) == (503, {"error": "TIMEOUT"})
        await asyncio.sleep(0.15)
        assert (await decide.handle(event(4, "LOGIN", success=False)))[0] == 200
        assert _failed_logins(decide, 5) == 2
        assert await decide.handle(login) == (503, {"error": "TIMEOUT"})
        assert await decide.handle(event(2, "LOGIN")) == (409, {"error": "STALE_SEQ"})

    asyncio.run(run())


def test_timed_out_event_survives_restart_without_money_effect(tmp_path: Any) -> None:
    from app.repositories.sessions import SQLiteSessionRepository

    async def run() -> None:
        path = tmp_path / "nights.sqlite3"
        decide = service(deadline=0.05, repo=SQLiteSessionRepository(path))
        assert (await decide.handle(start(gap_ms=125)))[0] == 200
        assert await decide.handle(event(3, "TRANSFER")) == (503, {"error": "TIMEOUT"})
        await asyncio.sleep(0.15)
        assert (await decide.handle(event(4, "LOGIN", success=False)))[0] == 200
        decide.repository.close()

        restored = service(deadline=0.05, repo=SQLiteSessionRepository(path))
        night = session_of(restored)
        assert set(night.processed) >= {1, 3, 4}
        assert night.accounts["A-113"].available == 80000
        assert [item.seq for item in night.history.for_key("account_id", "A-113")] == [3]
        reply = await restored.handle(event(5, "TRANSFER"))
        assert reply[1]["balance_after"] == 65000
        assert await restored.handle(event(3, "TRANSFER")) == (503, {"error": "TIMEOUT"})

    asyncio.run(run())


def test_unknown_account_is_reported_before_sequence_conflicts(tmp_path: Any) -> None:
    from app.repositories.sessions import SQLiteSessionRepository

    unknown = (400, {"error": "UNKNOWN_ACCOUNT"})

    async def run() -> None:
        path = tmp_path / "nights.sqlite3"
        decide = service(repo=SQLiteSessionRepository(path))
        assert await decide.handle(start()) == ACK
        answered = await decide.handle(event(2, "TRANSFER"))
        assert answered[0] == 200
        assert await decide.handle(event(2, "TRANSFER", account_id="A-999")) == unknown
        internal = {**VALID_OF_EACH_TYPE["TRANSFER"]["counterparty"], "account_id": "A-999"}
        assert await decide.handle(event(2, "TRANSFER", rail="INTERNAL", counterparty=internal)) == unknown
        assert await decide.handle(event(2, "TRANSFER")) == answered
        assert await decide.handle(event(3, "SESSION_END")) == ACK
        decide.repository.close()

        restored = service(repo=SQLiteSessionRepository(path))
        assert await restored.handle(event(2, "TRANSFER")) == answered
        assert await restored.handle(event(2, "TRANSFER", account_id="A-999")) == unknown
        assert await restored.handle(event(2, "LOGIN", device_id="D-x")) == (409, {"error": "PAYLOAD_MISMATCH"})

    asyncio.run(run())
