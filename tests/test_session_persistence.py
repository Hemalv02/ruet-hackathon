import asyncio
import copy
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.repositories.sessions import SQLiteSessionRepository, SessionCapacityError, SessionPersistenceError
from app.schemas.events import Event
from app.schemas.responses import ACK_BODY
from app.schemas.rules import CompiledRuleset, Ruleset, parse_compiled_rule
from app.schemas.session import AccountState, LiveRules, NightSession, SessionConfig, StoredResponse
from app.services.bank import BankService
from app.services.decide import DecideService
from app.services.facts import FactService
from app.services.rule_engine import RuleEngine
from app.services.validation import EventValidator
from tests.test_contract import EVENTS, VALID_OF_EACH_TYPE, encode


def delivery(seq: int, event_type: str, session_id: str = "S-014", **fields: Any) -> Event:
    source = EVENTS[1] if event_type == "SESSION_START" else VALID_OF_EACH_TYPE[event_type]
    ts = (datetime.fromisoformat(EVENTS[1]["ts"]) + timedelta(seconds=seq - 1)).isoformat()
    return EventValidator().validate(
        {**source, "session_id": session_id, "seq": seq, "ts": ts, "received_at": ts, **fields}
    )


def start(repository: SQLiteSessionRepository, session_id: str = "S-014") -> NightSession:
    config = copy.deepcopy(EVENTS[1]["config"])
    config["accounts"].append({"account_id": "A-200", "customer_id": "C-200", "balance": 10})
    event = delivery(1, "SESSION_START", session_id, config=config)
    session = repository.add(
        NightSession(
            session_id=session_id,
            config=SessionConfig.from_json(config),
            accounts={
                account["account_id"]: AccountState(account["account_id"], account["customer_id"], account["balance"])
                for account in config["accounts"]
            },
        )
    )
    source = Ruleset.from_json(config["rules"])
    commit(repository, session, event, {"error": "COMPILATION_FAILED"}, status=422, rules=LiveRules(source, None))
    return session


def commit(
    repository: SQLiteSessionRepository,
    session: NightSession,
    event: Event,
    body: dict[str, Any] = ACK_BODY,
    *,
    status: int = 200,
    processed: bool = True,
    rules: LiveRules | None = None,
) -> StoredResponse:
    response = StoredResponse(event.payload_key(), status, body)
    repository.commit(
        session,
        event,
        response,
        processed=processed,
        rules=rules,
        committed_seq=event.seq if processed else session.committed_seq,
    )
    if processed:
        session.committed_seq = event.seq
    return response


def money_body(decision: str, balance: int, *, actions: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {**ACK_BODY, "decision": decision, "balance_after": balance, "actions": actions or []}


def test_restart_restores_ledger_history_rules_and_responses(tmp_path: Path) -> None:
    path = tmp_path / "sessions.sqlite3"
    repository = SQLiteSessionRepository(path)
    session = start(repository)
    payee = EVENTS[6]["counterparty"]
    held = delivery(2, "TRANSFER", rail="INTERNAL", amount=1000, counterparty={**payee, "account_id": "A-200"})
    held_reply = commit(repository, session, held, money_body("HOLD", 79000))
    commit(repository, session, delivery(3, "ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
    commit(
        repository,
        session,
        delivery(4, "TRANSFER", amount=4000),
        money_body("DECLINE", 79000, actions=[{"type": "FREEZE", "account_id": "A-113"}]),
    )
    commit(repository, session, delivery(5, "ANALYST_VERDICT", ref_seq=4, verdict="FRAUD"))
    commit(repository, session, delivery(6, "SALARY_CREDIT", amount=1000), money_body("APPROVE", 80000))

    update = delivery(7, "RULES_UPDATE")
    source = Ruleset.from_json(update.data["rules"])
    rules = tuple(
        parse_compiled_rule(
            {
                "id": rule.id,
                "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
                "stop": False,
            }
        )
        for rule in source.evaluation_order()
    )
    live = LiveRules(source, CompiledRuleset(source.version, source.default_decision, source.default_reason, rules))
    commit(repository, session, update, rules=live)
    failed = delivery(8, "RULES_UPDATE", rules={**update.data["rules"], "version": "failed"})
    commit(repository, session, failed, {"error": "COMPILATION_FAILED"}, status=422)
    repository.advance_watermark(session, 9)
    session.committed_seq = 9
    timeout = commit(repository, session, delivery(11, "TRANSFER"), {"error": "TIMEOUT"}, status=503, processed=False)
    repository.close()

    repository = SQLiteSessionRepository(path)
    try:
        restored = repository.get(session.session_id)
        assert restored is not None
        assert restored.committed_seq == 9
        assert restored.next_seq == 10
        assert restored.responses[1].status == 422
        assert restored.responses[2] == held_reply
        assert restored.responses[8].status == 422
        assert restored.responses[11] == timeout
        assert 11 not in restored.processed
        assert restored.accounts["A-113"].available == 80000
        assert restored.accounts["A-113"].frozen
        assert restored.accounts["A-200"].available == 1010
        assert not restored.holds[2].open
        assert sum(restored.holds_used_by_hour.values()) == 1
        assert restored.rules == live
        subsequent = delivery(10, "TRANSFER")
        assert FactService().value("counterparty.confirmed_fraud", subsequent, restored) is True
        assert FactService().value("f.out_count_10m", subsequent, restored) == 2
    finally:
        repository.close()


def test_database_failure_does_not_store_reply_or_move_watermark(tmp_path: Path) -> None:
    path = tmp_path / "sessions.sqlite3"
    repository = SQLiteSessionRepository(path)
    session = start(repository)
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TRIGGER fail_watermark BEFORE UPDATE ON sessions
               WHEN NEW.committed_seq = 2 BEGIN SELECT RAISE(ABORT, 'test write failure'); END"""
        )
    with pytest.raises(SessionPersistenceError):
        commit(repository, session, delivery(2, "LOGIN"))
    repository.close()

    repository = SQLiteSessionRepository(path)
    try:
        restored = repository.get(session.session_id)
        assert restored is not None
        assert set(restored.responses) == {1}
        assert restored.committed_seq == 1
    finally:
        repository.close()


def test_completed_replay_respects_retention_time_and_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "sessions.sqlite3"
    clock = [100.0]
    monkeypatch.setattr("app.repositories.sessions.time", lambda: clock[0])
    options = {"completed_ttl_seconds": 10, "max_active_sessions": 1, "max_completed_sessions": 1}
    repository = SQLiteSessionRepository(path, **options)
    first = start(repository, "first")
    commit(repository, first, delivery(2, "SESSION_END", first.session_id))
    clock[0] += 1
    second = start(repository, "second")
    last_reply = commit(repository, second, delivery(2, "SESSION_END", second.session_id))
    assert repository.get(first.session_id) is None
    repository.close()

    repository = SQLiteSessionRepository(path, **options)
    try:
        restored = repository.get(second.session_id, response_seq=2)
        assert restored is not None
        assert restored.closed_seq == 2
        assert restored.responses == {2: last_reply}
        assert not restored.processed
        assert set(restored.accounts) == {"A-113", "A-200"}
        assert repository.count() == 1
        clock[0] += 10
        assert repository.get(second.session_id) is None
        assert repository.count() == 0
    finally:
        repository.close()


def test_database_limit_cannot_be_set_below_existing_database_size(tmp_path: Path) -> None:
    path = tmp_path / "sessions.sqlite3"
    repository = SQLiteSessionRepository(path)
    start(repository)
    repository.close()

    with pytest.raises(SessionPersistenceError, match="existing session database exceeds the configured limit"):
        SQLiteSessionRepository(path, max_database_bytes=4096)


def test_decide_service_replays_before_and_after_session_end_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "sessions.sqlite3"

    def new_service() -> DecideService:
        return DecideService(SQLiteSessionRepository(path), EventValidator(), BankService(FactService(), RuleEngine()))

    async def run() -> None:
        config = copy.deepcopy(EVENTS[1]["config"])
        config["rules"]["rules"] = []
        start_request = encode(delivery(1, "SESSION_START", config=config).data)
        first_transfer = encode(delivery(2, "TRANSFER", amount=3000).data)
        second_transfer = encode(delivery(3, "TRANSFER", amount=5000).data)

        service = new_service()
        try:
            assert await service.handle(start_request) == (200, ACK_BODY)
            original = await service.handle(first_transfer)
            assert original[1]["balance_after"] == 77000
        finally:
            await service.close()

        service = new_service()
        try:
            assert await service.handle(first_transfer) == original
            second = await service.handle(second_transfer)
            assert second[1]["balance_after"] == 72000
            assert await service.handle(encode(delivery(4, "SESSION_END").data)) == (200, ACK_BODY)
        finally:
            await service.close()

        service = new_service()
        try:
            assert await service.handle(first_transfer) == original
            assert await service.handle(second_transfer) == second
            assert await service.handle(encode(delivery(5, "TRANSFER").data)) == (400, {"error": "INVALID_FIELD"})
        finally:
            await service.close()

    asyncio.run(run())


def test_active_capacity_keeps_busy_nights_and_recovers_idle_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr("app.repositories.sessions.time", lambda: clock[0])
    repository = SQLiteSessionRepository(tmp_path / "sessions.sqlite3", active_idle_ttl_seconds=5, max_active_sessions=1)

    async def run() -> None:
        first = start(repository, "first")
        first.worker = asyncio.current_task()
        clock[0] += 6
        with pytest.raises(SessionCapacityError):
            start(repository, "second")
        assert repository.get(first.session_id) is first

        first.worker = None
        second = start(repository, "second")
        assert repository.get(second.session_id) is second
        assert repository.get(first.session_id) is None
        assert repository.count() == 1

    try:
        asyncio.run(run())
    finally:
        repository.close()


@pytest.mark.parametrize("persistent", [True, False])
def test_fresh_night_uses_its_own_opening_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "sessions.sqlite3" if persistent else Path(":memory:")

    def new_service() -> DecideService:
        return DecideService(SQLiteSessionRepository(path), EventValidator(), BankService(FactService(), RuleEngine()))

    def opening(session_id: str, balance: int, decision: str) -> bytes:
        config = copy.deepcopy(EVENTS[1]["config"])
        config["accounts"][0]["balance"] = balance
        config["rules"]["rules"] = []
        config["rules"]["default"]["decision"] = decision
        return encode(delivery(1, "SESSION_START", session_id, config=config).data)

    async def run() -> None:
        first_payload = encode(delivery(2, "TRANSFER", "first", amount=10000).data)
        night = new_service()
        try:
            assert await night.handle(opening("first", 80000, "APPROVE")) == (200, ACK_BODY)
            original = await night.handle(first_payload)
            assert (original[1]["decision"], original[1]["balance_after"]) == ("APPROVE", 70000)
        finally:
            await night.close()

        night = new_service()
        try:
            if persistent:
                assert await night.handle(first_payload) == original
            else:
                assert await night.handle(first_payload) == (400, {"error": "UNKNOWN_SESSION"})
            assert await night.handle(opening("second", 25000, "HOLD")) == (200, ACK_BODY)
            payload = encode(delivery(2, "TRANSFER", "second", amount=3000).data)
            reply = await night.handle(payload)
            assert (reply[1]["decision"], reply[1]["balance_after"]) == ("HOLD", 22000)
            altered = encode(delivery(2, "TRANSFER", "second", amount=5000).data)
            assert await night.handle(altered) == (409, {"error": "PAYLOAD_MISMATCH"})
            assert await night.handle(payload) == reply
            next_reply = await night.handle(encode(delivery(3, "TRANSFER", "second", amount=2000).data))
            assert next_reply[1]["balance_after"] == 20000
        finally:
            await night.close()

    asyncio.run(run())
    if not persistent:
        assert not list(tmp_path.iterdir())
