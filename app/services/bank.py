from __future__ import annotations

from typing import Any

from app.schemas.enums import Decision, EventType, Rail, ReasonCode, Verdict
from app.schemas.events import MISSING, Event
from app.schemas.keywords import is_echoed_fact
from app.schemas.responses import DecideResponse, FreezeAction
from app.schemas.session import HoldState, LiveRules, NightSession, dhaka_hour_key
from app.services.facts import FactService
from app.services.rule_engine import EngineResult, RuleEngine


def _render(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)


class BankService:
    def __init__(self, facts: FactService, engine: RuleEngine) -> None:
        self.facts = facts
        self.engine = engine

    def money_event(self, session: NightSession, event: Event, live: LiveRules) -> DecideResponse:
        response = self.pre_rule_response(session, event)
        if response is None:
            response = self.evaluate_money_out(session, event, live)
        assert response.balance_after is not None
        self.apply_money_response(session, event, response.decision, response.balance_after, bool(response.actions))
        return response

    def pre_rule_response(self, session: NightSession, event: Event) -> DecideResponse | None:
        account = session.accounts[event.data["account_id"]]
        amount: int = event.data["amount"]

        if event.is_money_in:
            return DecideResponse(
                decision=Decision.APPROVE,
                reason_codes=[ReasonCode.NONE],
                matched_rules=[],
                actions=[],
                balance_after=account.available + amount,
                explanation=f"APPROVE: {event.type.value} of {amount} credited to {account.account_id}; no rules.",
            )
        if account.frozen:
            return self._system_decline(session, event, ReasonCode.ACCOUNT_FROZEN, f"{account.account_id} is frozen")
        if account.available < amount:
            return self._system_decline(
                session,
                event,
                ReasonCode.INSUFFICIENT_FUNDS,
                f"available balance {account.available} is lower than the amount {amount}",
            )
        return None

    def evaluate_money_out(
        self,
        session: NightSession,
        event: Event,
        live: LiveRules,
    ) -> DecideResponse:
        account = session.accounts[event.data["account_id"]]
        amount: int = event.data["amount"]
        compiled = live.compiled
        facts: dict[str, Any] = {}
        if compiled is None:
            assert live.ruleset is not None
            result = EngineResult(live.ruleset.default_decision, [live.ruleset.default_reason])
        else:
            cache: dict[str, Any] = {}

            def read(name: str) -> Any:
                if name not in cache:
                    cache[name] = self.facts.value(name, event, session)
                return cache[name]

            result = self.engine.run(compiled, read)
            fact_names = [name for name in compiled.facts_read() if is_echoed_fact(name)]
            for name in fact_names:
                read(name)
            facts = {name: (None if cache[name] is MISSING else cache[name]) for name in fact_names}

        decision = result.decision
        reason_codes = list(result.reason_codes)
        note = ""
        if decision is Decision.HOLD:
            hour = dhaka_hour_key(event.ts)
            used = session.holds_used_by_hour.get(hour, 0)
            if used >= session.config.hold_capacity_per_hour:
                decision = Decision.APPROVE
                reason_codes = [ReasonCode.HOLD_CAPACITY_EXCEEDED]
                note = f"; hold capacity {session.config.hold_capacity_per_hour} for hour {hour} used up"

        freeze = decision is Decision.DECLINE and result.freeze
        balance_after = account.available
        if decision in {Decision.APPROVE, Decision.HOLD}:
            balance_after -= amount
        response = DecideResponse(
            decision=decision,
            reason_codes=reason_codes,
            matched_rules=result.matched_ids,
            actions=[FreezeAction(account_id=account.account_id)] if freeze else [],
            balance_after=balance_after,
            facts=facts,
            explanation="",
        )
        response.explanation = self._explain(response, note)
        return response

    @staticmethod
    def apply_money_response(
        session: NightSession, event: Event, decision: Decision, balance_after: int, freeze: bool
    ) -> None:
        account = session.accounts[event.data["account_id"]]
        account.available = balance_after
        if freeze:
            account.frozen = True
        internal_id = (
            event.data["counterparty"]["account_id"]
            if event.type is EventType.TRANSFER and event.data["rail"] == Rail.INTERNAL
            else None
        )
        amount = event.data["amount"]
        if decision is Decision.APPROVE and internal_id is not None:
            session.accounts[internal_id].available += amount
        if decision is Decision.HOLD:
            hold_hour = dhaka_hour_key(event.ts)
            session.holds_used_by_hour[hold_hour] = session.holds_used_by_hour.get(hold_hour, 0) + 1
            session.holds[event.seq] = HoldState(event.seq, account.account_id, amount, internal_id)
        session.decisions[event.seq] = decision

    def _system_decline(self, session: NightSession, event: Event, reason: ReasonCode, why: str) -> DecideResponse:
        account = session.accounts[event.data["account_id"]]
        return DecideResponse(
            decision=Decision.DECLINE,
            reason_codes=[reason],
            matched_rules=[],
            actions=[],
            balance_after=account.available,
            explanation=f"DECLINE ({reason.value}): {why}.",
        )

    def _explain(self, response: DecideResponse, note: str) -> str:
        reasons = ", ".join(r.value for r in response.reason_codes)
        by = f"by {', '.join(response.matched_rules)}" if response.matched_rules else "by the ruleset default"
        facts = ", ".join(f"{k}={_render(v)}" for k, v in (response.facts or {}).items())
        freeze = " and FREEZE" if response.actions else ""
        tail = f"; facts: {facts}" if facts else ""
        return f"{response.decision.value}{freeze} {by} ({reasons}){note}{tail}."

    @staticmethod
    def analyst_verdict(session: NightSession, event: Event) -> None:
        ref_seq: int = event.data["ref_seq"]
        verdict = Verdict(event.data["verdict"])
        if ref_seq >= event.seq:
            return
        target = session.processed.get(ref_seq)
        if target is None:
            return

        if verdict is Verdict.FRAUD and target.type is EventType.TRANSFER:
            session.confirmed_fraud_payees.add(target.data["counterparty"]["account_id"])

        hold = session.holds.get(ref_seq)
        if hold is None or not hold.open or session.decisions.get(ref_seq) is not Decision.HOLD:
            return
        hold.open = False
        if verdict is Verdict.FRAUD:
            session.accounts[hold.account_id].available += hold.amount
        elif hold.internal_to is not None:
            session.accounts[hold.internal_to].available += hold.amount
