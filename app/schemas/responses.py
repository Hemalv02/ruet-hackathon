from __future__ import annotations

import json
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from app.schemas.enums import ActionType, Decision, ErrorCode, ReasonCode

FactValue = StrictBool | StrictInt | StrictStr | None

_OPTIONAL_KEYS: Final = ("balance_after", "facts", "explanation")


def encode_http_body(body: dict[str, Any]) -> bytes:
    return json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class ResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, use_enum_values=False)


class FreezeAction(ResponseModel):
    type: Literal[ActionType.FREEZE] = ActionType.FREEZE
    account_id: StrictStr


class DecideResponse(ResponseModel):
    decision: Decision
    reason_codes: list[ReasonCode] = Field(min_length=1)
    matched_rules: list[StrictStr]
    actions: list[FreezeAction] = Field(max_length=1)
    balance_after: StrictInt | None = None
    facts: dict[str, FactValue] | None = None
    explanation: StrictStr | None = None

    @classmethod
    def ack(cls) -> DecideResponse:
        return cls(decision=Decision.ACK, reason_codes=[ReasonCode.NONE], matched_rules=[], actions=[])

    def body(self) -> dict[str, Any]:
        dumped = self.model_dump(mode="json")
        for key in _OPTIONAL_KEYS:
            if dumped[key] is None:
                del dumped[key]
        return dumped


class ErrorResponse(ResponseModel):
    error: ErrorCode

    def body(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


ACK_BODY: Final[dict[str, Any]] = DecideResponse.ack().body()
