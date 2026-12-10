import asyncio
from copy import deepcopy

from app.schemas.events import MISSING
from app.services.validation import EventValidator
from tests.test_contract import EVENTS, VALID_OF_EACH_TYPE, encode
from tests.test_engine import TableCompiler, make_service


def test_duplicate_ignores_extra_fields_and_received_at() -> None:
    async def run() -> None:
        service = make_service()
        start = EVENTS[1]
        reply = await service.handle(encode(start))
        assert reply[0] == 200

        replay = deepcopy(start)
        replay["ignored"] = {"marker": 1}
        replay["config"]["accounts"][0]["ignored"] = False
        replay["config"]["rules"]["rules"][0]["ignored"] = [5]
        assert await service.handle(encode(replay)) == reply

        replay["received_at"] = "2026-12-10T22:30:01+06:00"
        assert await service.handle(encode(replay)) == reply

        replay["config"]["hold_capacity_per_hour"] += 1
        assert await service.handle(encode(replay)) == (409, {"error": "PAYLOAD_MISMATCH"})

    asyncio.run(run())


def test_money_out_ignores_keyword_from_another_event_type() -> None:
    text = (
        'If the merchant category is equal to "GROCERY", then decline it as card testing '
        "and don't check any further rules."
    )
    rule = {
        "id": "merchant-category",
        "when": {"fact": "event.merchant.category", "op": "eq", "value": "GROCERY"},
        "then": {"decision": "DECLINE", "reason": "CARD_TESTING"},
        "stop": True,
    }

    async def run() -> None:
        service = make_service(TableCompiler({text: rule}))
        start = deepcopy(EVENTS[1])
        start["config"]["rules"]["rules"] = [
            {"id": rule["id"], "priority": 1, "enabled": True, "text": text}
        ]
        assert (await service.handle(encode(start)))[0] == 200

        transfer = EVENTS[6] | {"seq": 2, "merchant": {"category": "GROCERY"}}
        status, body = await service.handle(encode(transfer))
        assert status == 200
        assert body["decision"] == "APPROVE"
        assert body["matched_rules"] == []
        assert body["balance_after"] == 65000

        card = VALID_OF_EACH_TYPE["CARD_TXN"] | {"seq": 3}
        status, body = await service.handle(encode(card))
        assert status == 200
        assert body["decision"] == "DECLINE"
        assert body["matched_rules"] == [rule["id"]]

    asyncio.run(run())


def test_unlisted_fields_are_ignored_everywhere() -> None:
    validator = EventValidator()
    login = validator.validate(EVENTS[2] | {"amount": 7000})
    cashout = validator.validate(VALID_OF_EACH_TYPE["MFS_CASHOUT"] | {"device_id": "D-ff02"})

    assert login.get("amount") is MISSING
    assert login.direct_value("amount") is MISSING
    assert cashout.get("device_id") is MISSING
    assert cashout.direct_value("device_id") is MISSING


def test_history_features_ignore_unlisted_inputs() -> None:
    text = (
        "If the number of earlier transfers or MFS cash-outs of at least 10000 Taka from the same device "
        "in the 60 minutes before this one is 1, and the total amount from earlier transfers or logins of "
        "the same customer in the 60 minutes before this one is 7000 Taka, then hold it for the analysts "
        "as an account takeover and keep checking the rest."
    )
    rule = {
        "id": "optional-history-inputs",
        "when": {
            "all": [
                {"fact": "f.dev_big_60m", "op": "eq", "value": 1},
                {"fact": "f.cust_amt_60m", "op": "eq", "value": 7000},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
        "stop": False,
    }

    async def run() -> None:
        service = make_service(TableCompiler({text: rule}))
        start = deepcopy(EVENTS[1])
        start["config"]["rules"]["rules"] = [{"id": rule["id"], "priority": 1, "enabled": True, "text": text}]
        assert (await service.handle(encode(start)))[0] == 200
        assert (await service.handle(encode(EVENTS[2] | {"amount": 7000})))[0] == 200

        cashout = VALID_OF_EACH_TYPE["MFS_CASHOUT"] | {
            "seq": 3,
            "ts": "2026-12-10T23:10:00+06:00",
            "received_at": "2026-12-10T23:10:00+06:00",
            "device_id": "D-ff02",
            "amount": 10000,
        }
        assert (await service.handle(encode(cashout)))[0] == 200

        status, body = await service.handle(encode(EVENTS[6] | {"seq": 4}))
        assert status == 200
        assert body["decision"] == "APPROVE"
        assert body["facts"] == {"f.dev_big_60m": 0, "f.cust_amt_60m": 0}

    asyncio.run(run())
