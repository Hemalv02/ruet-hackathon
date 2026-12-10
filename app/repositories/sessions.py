from __future__ import annotations

from typing import Protocol

from app.schemas.session import NightSession


class SessionRepository(Protocol):
    def get(self, session_id: str) -> NightSession | None: ...

    def add(self, session: NightSession) -> NightSession: ...

    def count(self) -> int: ...


class InMemorySessionRepository:
    def __init__(self) -> None:
        self._sessions: dict[str, NightSession] = {}

    def get(self, session_id: str) -> NightSession | None:
        return self._sessions.get(session_id)

    def add(self, session: NightSession) -> NightSession:
        return self._sessions.setdefault(session.session_id, session)

    def count(self) -> int:
        return len(self._sessions)
