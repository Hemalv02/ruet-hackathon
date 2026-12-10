from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from time import time
from typing import Protocol

from app.schemas.enums import Decision, EventType
from app.schemas.events import Event, parse_timestamp
from app.schemas.rules import CompiledRuleset, Ruleset, compiled_rule_to_json, parse_compiled_rule

logger = logging.getLogger(__name__)
from app.schemas.session import AccountState, LiveRules, NightSession, SessionConfig, StoredResponse
from app.services.bank import BankService


class SessionCapacityError(RuntimeError):
    pass


class SessionPersistenceError(RuntimeError):
    pass


class SessionRepository(Protocol):
    def get(self, session_id: str, *, response_seq: int | None = None) -> NightSession | None: ...

    def add(self, session: NightSession) -> NightSession: ...

    def count(self) -> int: ...

    def commit(
        self,
        session: NightSession,
        event: Event,
        response: StoredResponse,
        *,
        processed: bool,
        rules: LiveRules | None = None,
        committed_seq: int | None = None,
    ) -> None: ...

    def record_history(self, session: NightSession, event: Event, committed_seq: int) -> None: ...

    def advance_watermark(self, session: NightSession, committed_seq: int) -> None: ...

    def discard(self, session: NightSession) -> None: ...

    def close(self) -> None: ...


class InMemorySessionRepository:
    def __init__(self) -> None:
        self._sessions: dict[str, NightSession] = {}

    def get(self, session_id: str, *, response_seq: int | None = None) -> NightSession | None:
        return self._sessions.get(session_id)

    def add(self, session: NightSession) -> NightSession:
        return self._sessions.setdefault(session.session_id, session)

    def count(self) -> int:
        return len(self._sessions)

    def commit(
        self,
        session: NightSession,
        event: Event,
        response: StoredResponse,
        *,
        processed: bool,
        rules: LiveRules | None = None,
        committed_seq: int | None = None,
    ) -> None:
        pass

    def record_history(self, session: NightSession, event: Event, committed_seq: int) -> None:
        pass

    def advance_watermark(self, session: NightSession, committed_seq: int) -> None:
        pass

    def discard(self, session: NightSession) -> None:
        if not session.committed_seq and self._sessions.get(session.session_id) is session:
            del self._sessions[session.session_id]

    def close(self) -> None:
        pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    committed_seq INTEGER NOT NULL DEFAULT 0,
    closed_seq INTEGER,
    updated_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS completed_sessions_age ON sessions(completed_at)
    WHERE completed_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS active_sessions_age ON sessions(updated_at)
    WHERE completed_at IS NULL;
CREATE TABLE IF NOT EXISTS session_events (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    payload_key TEXT NOT NULL,
    status INTEGER NOT NULL,
    body TEXT NOT NULL,
    event TEXT,
    rules TEXT,
    PRIMARY KEY (session_id, seq)
);
"""


class SQLiteSessionRepository:
    """Persist replies and the inputs needed to restore session effects in sequence order."""

    def __init__(
        self,
        path: Path,
        *,
        active_idle_ttl_seconds: float = 259_200,
        completed_ttl_seconds: float = 172_800,
        max_active_sessions: int = 1_024,
        max_completed_sessions: int = 4_096,
        max_database_bytes: int = 512 * 1024 * 1024,
    ) -> None:
        self.active_idle_ttl_seconds = active_idle_ttl_seconds
        self.completed_ttl_seconds = completed_ttl_seconds
        self.max_active_sessions = max_active_sessions
        self.max_completed_sessions = max_completed_sessions
        self._active: dict[str, NightSession] = {}
        self._uncommitted: set[str] = set()
        self._next_prune = 0.0
        try:
            if path != Path(":memory:"):
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "ab") as file:
                    os.fchmod(file.fileno(), 0o600)
            self._connection = sqlite3.connect(path, timeout=0.1)
            try:
                self._connection.execute("PRAGMA journal_mode = WAL")
                self._connection.execute("PRAGMA synchronous = NORMAL")
                self._connection.execute("PRAGMA temp_store = MEMORY")
                self._connection.execute("PRAGMA foreign_keys = ON")
                page_size = self._connection.execute("PRAGMA page_size").fetchone()[0]
                max_pages = max_database_bytes // page_size
                if max_pages < 1:
                    raise SessionPersistenceError("session database limit must allow at least one page")
                pages = self._connection.execute(f"PRAGMA max_page_count = {max_pages}").fetchone()[0]
                if pages > max_pages:
                    raise SessionPersistenceError("existing session database exceeds the configured limit")
                self._connection.execute("PRAGMA journal_size_limit = 4194304")
                self._connection.executescript(_SCHEMA)
            except (sqlite3.Error, SessionPersistenceError):
                self._connection.close()
                raise
        except (OSError, sqlite3.Error) as error:
            raise SessionPersistenceError("could not open session database") from error

    def get(self, session_id: str, *, response_seq: int | None = None) -> NightSession | None:
        now = time()
        try:
            self._prune(now)
            active = self._active.get(session_id)
            if active is not None:
                return active
            row = self._connection.execute(
                """SELECT config, committed_seq, closed_seq FROM sessions
                   WHERE session_id = ? AND (completed_at IS NULL OR completed_at > ?)""",
                (session_id, now - self.completed_ttl_seconds),
            ).fetchone()
            if row is None:
                return None
            session = self._restore(session_id, *row, response_seq=response_seq)
            if session.closed_seq is None:
                self._active[session_id] = session
            return session
        except (sqlite3.Error, ValueError, KeyError, TypeError) as error:
            raise SessionPersistenceError("could not load session") from error

    def add(self, session: NightSession) -> NightSession:
        existing = self.get(session.session_id)
        if existing is not None:
            return existing
        try:
            if self._active_count() >= self.max_active_sessions:
                self._prune(time(), force=True)
                if self._active_count() >= self.max_active_sessions:
                    raise SessionCapacityError("active session capacity reached")
        except sqlite3.Error as error:
            raise SessionPersistenceError("could not check active session capacity") from error
        self._active[session.session_id] = session
        self._uncommitted.add(session.session_id)
        return session

    def count(self) -> int:
        try:
            self._prune(time())
            row = self._connection.execute("SELECT count(*) FROM sessions").fetchone()
            return int(row[0]) + len(self._uncommitted)
        except sqlite3.Error as error:
            raise SessionPersistenceError("could not count sessions") from error

    def commit(
        self,
        session: NightSession,
        event: Event,
        response: StoredResponse,
        *,
        processed: bool,
        rules: LiveRules | None = None,
        committed_seq: int | None = None,
    ) -> None:
        now = time()
        watermark = session.committed_seq if committed_seq is None else committed_seq
        starting = event.type is EventType.SESSION_START and processed
        closing = event.type is EventType.SESSION_END and processed
        try:
            with self._connection:
                if starting:
                    self._connection.execute(
                        "INSERT INTO sessions(session_id, config, updated_at) VALUES (?, ?, ?)",
                        (session.session_id, _encode(event.data["config"]), now),
                    )
                self._connection.execute(
                    """INSERT INTO session_events(session_id, seq, payload_key, status, body, event, rules)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        session.session_id,
                        event.seq,
                        response.payload_key,
                        response.status,
                        _encode(response.body),
                        _encode(event.data) if processed else None,
                        _encode_rules(rules) if rules is not None else None,
                    ),
                )
                if closing:
                    self._connection.execute(
                        """UPDATE sessions SET committed_seq = max(committed_seq, ?),
                                               closed_seq = ?, updated_at = ?, completed_at = ?
                           WHERE session_id = ?""",
                        (watermark, event.seq, now, now, session.session_id),
                    )
                    self._trim_completed()
                else:
                    self._update_watermark(session.session_id, watermark, now)
        except (sqlite3.Error, OverflowError, ValueError) as error:
            raise SessionPersistenceError("could not commit session event") from error
        if starting:
            self._uncommitted.discard(session.session_id)
        if closing:
            self._active.pop(session.session_id, None)

    def record_history(self, session: NightSession, event: Event, committed_seq: int) -> None:
        try:
            with self._connection:
                self._connection.execute(
                    "UPDATE session_events SET event = ? WHERE session_id = ? AND seq = ?",
                    (_encode(event.data), session.session_id, event.seq),
                )
                self._update_watermark(session.session_id, committed_seq, time())
        except (sqlite3.Error, OverflowError, ValueError) as error:
            raise SessionPersistenceError("could not record event history") from error

    def advance_watermark(self, session: NightSession, committed_seq: int) -> None:
        try:
            with self._connection:
                self._update_watermark(session.session_id, committed_seq, time())
        except (sqlite3.Error, OverflowError) as error:
            raise SessionPersistenceError("could not commit sequence watermark") from error

    def discard(self, session: NightSession) -> None:
        if session.session_id in self._uncommitted and self._active.get(session.session_id) is session:
            self._uncommitted.remove(session.session_id)
            del self._active[session.session_id]

    def close(self) -> None:
        self._connection.close()

    def _active_count(self) -> int:
        row = self._connection.execute("SELECT count(*) FROM sessions WHERE completed_at IS NULL").fetchone()
        return int(row[0]) + len(self._uncommitted)

    def _update_watermark(self, session_id: str, watermark: int, now: float) -> None:
        result = self._connection.execute(
            "UPDATE sessions SET committed_seq = max(committed_seq, ?), updated_at = ? WHERE session_id = ?",
            (watermark, now, session_id),
        )
        if result.rowcount != 1:
            raise SessionPersistenceError("session must be started before committing events")

    def _prune(self, now: float, *, force: bool = False) -> None:
        if not force and now < self._next_prune:
            return
        try:
            self._delete_expired(now)
        except sqlite3.Error:
            if force:
                raise
            logger.exception("Session cleanup failed")
        self._next_prune = now + min(60, self.active_idle_ttl_seconds, self.completed_ttl_seconds)

    def _delete_expired(self, now: float) -> None:
        with self._connection:
            self._connection.execute(
                "DELETE FROM sessions WHERE completed_at <= ?", (now - self.completed_ttl_seconds,)
            )
            idle_rows = self._connection.execute(
                "SELECT session_id FROM sessions WHERE completed_at IS NULL AND updated_at <= ?",
                (now - self.active_idle_ttl_seconds,),
            )
            expired = [row for row in idle_rows if not self._busy(row[0])]
            self._connection.executemany("DELETE FROM sessions WHERE session_id = ?", expired)
        for (session_id,) in expired:
            self._active.pop(session_id, None)

    def _busy(self, session_id: str) -> bool:
        session = self._active.get(session_id)
        return session is not None and (session.worker is not None or bool(session.outstanding))

    def _trim_completed(self) -> None:
        self._connection.execute(
            """DELETE FROM sessions WHERE session_id IN (
                   SELECT session_id FROM sessions WHERE completed_at IS NOT NULL
                   ORDER BY completed_at DESC, rowid DESC LIMIT -1 OFFSET ?
               )""",
            (self.max_completed_sessions,),
        )

    def _restore(
        self,
        session_id: str,
        config_json: str,
        committed_seq: int,
        closed_seq: int | None,
        *,
        response_seq: int | None,
    ) -> NightSession:
        config = json.loads(config_json)
        replay_only = closed_seq is not None and response_seq is not None
        session = NightSession(
            session_id=session_id,
            config=SessionConfig.from_json(config),
            accounts={
                account["account_id"]: AccountState(account["account_id"], account["customer_id"], account["balance"])
                for account in config["accounts"]
            },
            committed_seq=committed_seq,
            next_seq=committed_seq + 1,
            closed_seq=closed_seq,
        )
        if replay_only:
            rows = self._connection.execute(
                """SELECT seq, payload_key, status, body, NULL, NULL FROM session_events
                   WHERE session_id = ? AND seq = ?""",
                (session_id, response_seq),
            )
        else:
            rows = self._connection.execute(
                """SELECT seq, payload_key, status, body, event, rules FROM session_events
                   WHERE session_id = ? ORDER BY seq""",
                (session_id,),
            )
        for seq, payload_key, status, body_json, event_json, rules_json in rows:
            body = json.loads(body_json)
            session.responses[seq] = StoredResponse(payload_key, status, body)
            if event_json is None:
                continue
            event = _decode_event(event_json)
            if status in (500, 503):
                pass
            elif rules_json is not None:
                session.rules = _decode_rules(event, rules_json)
            elif event.is_money:
                BankService.apply_money_response(
                    session, event, Decision(body["decision"]), body["balance_after"], bool(body["actions"])
                )
            elif event.type is EventType.ANALYST_VERDICT:
                BankService.analyst_verdict(session, event)
            session.history.append(event)
            session.processed[seq] = event
        return session


def _encode(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _encode_rules(rules: LiveRules) -> str:
    return _encode(None if rules.compiled is None else [compiled_rule_to_json(rule) for rule in rules.compiled.rules])


def _decode_event(value: str) -> Event:
    data = json.loads(value)
    ts = parse_timestamp(data["ts"])
    received_at = parse_timestamp(data["received_at"])
    if ts is None or received_at is None:
        raise ValueError("invalid stored timestamp")
    return Event(data["session_id"], data["seq"], EventType(data["type"]), ts, received_at, data)


def _decode_rules(event: Event, value: str) -> LiveRules:
    data = event.data["config"]["rules"] if event.type is EventType.SESSION_START else event.data["rules"]
    source = Ruleset.from_json(data)
    rules = json.loads(value)
    compiled = None
    if rules is not None:
        compiled = CompiledRuleset(
            source.version, source.default_decision, source.default_reason, tuple(parse_compiled_rule(rule) for rule in rules)
        )
    return LiveRules(source, compiled)
