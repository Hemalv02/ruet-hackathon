from datetime import timedelta, timezone
from enum import StrEnum
from typing import Final

DHAKA_TZ: Final = timezone(timedelta(hours=6), "Asia/Dhaka")


class EventType(StrEnum):
    ANALYST_VERDICT = "ANALYST_VERDICT"
    BENEFICIARY_ADD = "BENEFICIARY_ADD"
    BILL_PAY = "BILL_PAY"
    CARD_TXN = "CARD_TXN"
    DEVICE_CHANGE = "DEVICE_CHANGE"
    LOGIN = "LOGIN"
    MFS_CASHOUT = "MFS_CASHOUT"
    PASSWORD_RESET = "PASSWORD_RESET"
    REMITTANCE_IN = "REMITTANCE_IN"
    RULES_UPDATE = "RULES_UPDATE"
    SALARY_CREDIT = "SALARY_CREDIT"
    SESSION_END = "SESSION_END"
    SESSION_START = "SESSION_START"
    SIM_SWAP = "SIM_SWAP"
    TRANSFER = "TRANSFER"


MONEY_IN_TYPES: Final = frozenset({EventType.SALARY_CREDIT, EventType.REMITTANCE_IN})
MONEY_OUT_TYPES: Final = frozenset(
    {EventType.TRANSFER, EventType.MFS_CASHOUT, EventType.CARD_TXN, EventType.BILL_PAY}
)
MONEY_TYPES: Final = MONEY_IN_TYPES | MONEY_OUT_TYPES
OUTGOING_PAYMENT_TYPES: Final = MONEY_OUT_TYPES
RULESET_TYPES: Final = frozenset({EventType.SESSION_START, EventType.RULES_UPDATE})


class Rail(StrEnum):
    NPSB = "NPSB"
    BEFTN = "BEFTN"
    RTGS = "RTGS"
    INTERNAL = "INTERNAL"


class Segment(StrEnum):
    STUDENT = "STUDENT"
    SALARIED = "SALARIED"
    BUSINESS = "BUSINESS"
    ELDERLY = "ELDERLY"
    EXPAT_FAMILY = "EXPAT_FAMILY"
    GENERAL = "GENERAL"


class AgeBand(StrEnum):
    AGE_18_25 = "18-25"
    AGE_26_35 = "26-35"
    AGE_36_45 = "36-45"
    AGE_46_59 = "46-59"
    AGE_60_PLUS = "60+"


class EntryMode(StrEnum):
    ONLINE = "ONLINE"
    POS = "POS"


class Verdict(StrEnum):
    FRAUD = "FRAUD"
    LEGIT = "LEGIT"


class Decision(StrEnum):
    APPROVE = "APPROVE"
    HOLD = "HOLD"
    DECLINE = "DECLINE"
    ACK = "ACK"


RULE_DECISIONS: Final = frozenset({Decision.APPROVE, Decision.HOLD, Decision.DECLINE})


class ReasonCode(StrEnum):
    ACCOUNT_TAKEOVER = "ACCOUNT_TAKEOVER"
    MULE_ACTIVITY = "MULE_ACTIVITY"
    SOCIAL_ENGINEERING_SCAM = "SOCIAL_ENGINEERING_SCAM"
    CARD_TESTING = "CARD_TESTING"
    DORMANT_REACTIVATION = "DORMANT_REACTIVATION"
    NONE = "NONE"
    ACCOUNT_FROZEN = "ACCOUNT_FROZEN"
    INSUFFICIENT_FUNDS = "INSUFFICIENT_FUNDS"
    HOLD_CAPACITY_EXCEEDED = "HOLD_CAPACITY_EXCEEDED"


FRAUD_FAMILIES: Final = frozenset(
    {
        ReasonCode.ACCOUNT_TAKEOVER,
        ReasonCode.MULE_ACTIVITY,
        ReasonCode.SOCIAL_ENGINEERING_SCAM,
        ReasonCode.CARD_TESTING,
        ReasonCode.DORMANT_REACTIVATION,
    }
)
RULE_REASONS: Final = FRAUD_FAMILIES | {ReasonCode.NONE}
SYSTEM_REASONS: Final = frozenset(
    {ReasonCode.ACCOUNT_FROZEN, ReasonCode.INSUFFICIENT_FUNDS, ReasonCode.HOLD_CAPACITY_EXCEEDED}
)


class ActionType(StrEnum):
    FREEZE = "FREEZE"


class ErrorCode(StrEnum):
    MALFORMED_JSON = "MALFORMED_JSON"
    MISSING_FIELD = "MISSING_FIELD"
    INVALID_FIELD = "INVALID_FIELD"
    UNKNOWN_TYPE = "UNKNOWN_TYPE"
    UNKNOWN_SESSION = "UNKNOWN_SESSION"
    UNKNOWN_ACCOUNT = "UNKNOWN_ACCOUNT"
    PAYLOAD_MISMATCH = "PAYLOAD_MISMATCH"
    STALE_SEQ = "STALE_SEQ"
    COMPILATION_FAILED = "COMPILATION_FAILED"


ERROR_STATUS: Final[dict[ErrorCode, int]] = {
    ErrorCode.MALFORMED_JSON: 400,
    ErrorCode.MISSING_FIELD: 400,
    ErrorCode.INVALID_FIELD: 400,
    ErrorCode.UNKNOWN_TYPE: 400,
    ErrorCode.UNKNOWN_SESSION: 400,
    ErrorCode.UNKNOWN_ACCOUNT: 400,
    ErrorCode.PAYLOAD_MISMATCH: 409,
    ErrorCode.STALE_SEQ: 409,
    ErrorCode.COMPILATION_FAILED: 422,
}

NON_CONSUMING_ERRORS: Final = frozenset(code for code, status in ERROR_STATUS.items() if status == 400)


class Operator(StrEnum):
    EQ = "eq"
    NEQ = "neq"
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    IN = "in"
    NOT_IN = "not_in"
    CONTAINS_ANY = "contains_any"
    IS_MISSING = "is_missing"


EQUALITY_OPERATORS: Final = frozenset({Operator.EQ, Operator.NEQ})
NUMERIC_OPERATORS: Final = frozenset({Operator.GT, Operator.GTE, Operator.LT, Operator.LTE})
LIST_OPERATORS: Final = frozenset({Operator.IN, Operator.NOT_IN})

HEALTH_READY_SECONDS: Final = 90
DECIDE_TIMEOUT_SECONDS: Final = 8
DEFAULT_GAP_TIMEOUT_MS: Final = 1500
OOO_WAVE_STAGGER_MS: Final = 100
LATE_COPY_MIN_DELAY_SECONDS: Final = 4
RUSH_HOUR_MAX_REQUESTS: Final = 30
LEGIT_PENALTY_FACTOR: Final = 1.5
MAX_RULE_NESTING: Final = 5
