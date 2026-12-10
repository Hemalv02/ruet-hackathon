from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import time
from typing import Any, Final


_NANODOLLARS: Final = 1_000_000_000
# Standard nanodollars per token for ordinary input, cached input, 30m and 12h writes, and output.
_RATES: Final = {
    "gpt-6.2-sol": (2_000, 100, 2_500, 5_000, 10_000),
    "gpt-6.2-astra": (8_000, 400, 10_000, 20_000, 40_000),
    "claude-haiku-5-5": (100, 10, 125, 200, 500),
}


class BudgetLimit(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RequestReservation:
    rates: tuple[int, int, int, int, int]
    tokens: int
    nanodollars: int


class OpenAIRequestBudget:
    def __init__(
        self, path: Path, requests_per_minute: int, requests_per_day: int, tokens_per_minute: int, spend_limit: Decimal,
    ) -> None:
        self.path = path
        self.requests_per_minute = requests_per_minute
        self.requests_per_day = requests_per_day
        self.tokens_per_minute = tokens_per_minute
        self.spend_limit = int(spend_limit * _NANODOLLARS)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS openai_usage (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    updated REAL NOT NULL,
                    token_credit REAL NOT NULL,
                    spend INTEGER NOT NULL,
                    blocked_until REAL NOT NULL
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS openai_requests (admitted REAL NOT NULL)")
            db.execute(
                "INSERT OR IGNORE INTO openai_usage (id, updated, token_credit, spend, blocked_until) VALUES (1, ?, ?, 0, 0)",
                (time(), tokens_per_minute),
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def reserve(self, model: str, input_bytes: int, output_limit: int) -> RequestReservation:
        rates = _RATES.get(model)
        if rates is None:
            raise BudgetLimit(f"no Standard pricing configured for {model}")
        # Rate-limit admission uses an estimate that is reconciled with returned usage.
        tokens = (input_bytes + 3) // 4 + 128
        # Reserve conservatively against the spend limit using input bytes and the output cap.
        cost = (input_bytes + 4_096) * rates[3] + output_limit * rates[4]
        try:
            with self._transaction() as db:
                now = time()
                updated, credits, spend, blocked = db.execute(
                    "SELECT updated, token_credit, spend, blocked_until FROM openai_usage WHERE id = 1"
                ).fetchone()
                elapsed = max(0, now - updated)
                credits = min(self.tokens_per_minute, credits + elapsed * self.tokens_per_minute / 60)
                if spend + cost > self.spend_limit:
                    raise BudgetLimit("spend limit would be exceeded")
                if now < blocked:
                    raise BudgetLimit("provider asked the client to wait")
                if credits < tokens:
                    raise BudgetLimit("token rate limit would be exceeded")
                db.execute("DELETE FROM openai_requests WHERE admitted <= ?", (now - 86400,))
                daily, minute = db.execute(
                    "SELECT COUNT(*), COUNT(CASE WHEN admitted > ? THEN 1 END) FROM openai_requests", (now - 60,)
                ).fetchone()
                if daily >= self.requests_per_day or minute >= self.requests_per_minute:
                    raise BudgetLimit("request rate limit would be exceeded")
                db.execute("INSERT INTO openai_requests (admitted) VALUES (?)", (now,))
                db.execute(
                    "UPDATE openai_usage SET updated = ?, token_credit = ?, spend = ? WHERE id = 1",
                    (max(now, updated), credits - tokens, spend + cost),
                )
        except sqlite3.Error as error:
            raise BudgetLimit("budget ledger unavailable") from error
        return RequestReservation(rates, tokens, cost)

    def settle(self, reservation: RequestReservation, usage: dict[str, Any]) -> float:
        details = usage.get("input_tokens_details") or {}
        written = details.get("cache_write_tokens") or 0
        cached = details.get("cached_tokens") or 0
        long_write = (details.get("cache_write_tokens_details") or {}).get("ttl_12h_tokens") or 0
        regular_rate, cached_rate, write_rate, long_write_rate, output_rate = reservation.rates
        input_tokens, output_tokens = usage["input_tokens"], usage["output_tokens"]
        actual = (
            max(0, input_tokens - cached - written) * regular_rate + cached * cached_rate
            + (written - long_write) * write_rate + long_write * long_write_rate + output_tokens * output_rate
        )
        with self._transaction() as db:
            db.execute(
                "UPDATE openai_usage SET token_credit = token_credit + ?, spend = spend + ? WHERE id = 1",
                (reservation.tokens - input_tokens - output_tokens, actual - reservation.nanodollars),
            )
        return actual / _NANODOLLARS

    def reject(self, reservation: RequestReservation, retry_after: float = 0.0) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE openai_usage SET spend = spend - ?, blocked_until = MAX(blocked_until, ?) WHERE id = 1",
                (reservation.nanodollars, time() + retry_after),
            )
