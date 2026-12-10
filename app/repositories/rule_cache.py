from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


class RuleCacheRepository(Protocol):
    def get(self, text: str) -> dict[str, Any] | None: ...

    def put(self, text: str, rule: dict[str, Any]) -> None: ...


class InMemoryRuleCache:
    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self._entries: dict[str, dict[str, Any]] = {}

    def key(self, text: str) -> str:
        return hashlib.sha256(f"{self.namespace}\n{normalize_text(text)}".encode()).hexdigest()

    def get(self, text: str) -> dict[str, Any] | None:
        return self._entries.get(self.key(text))

    def put(self, text: str, rule: dict[str, Any]) -> None:
        self._entries[self.key(text)] = rule


class FileRuleCache(InMemoryRuleCache):
    def __init__(self, namespace: str, path: Path) -> None:
        super().__init__(namespace)
        self.path = path
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open(encoding="utf-8") as file:
                for line in file:
                    try:
                        entry = json.loads(line)
                        self._entries[entry["key"]] = entry["rule"]
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            logger.exception("Could not read rule cache")

    def put(self, text: str, rule: dict[str, Any]) -> None:
        key = self.key(text)
        if self._entries.get(key) == rule:
            return
        super().put(text, rule)
        line = json.dumps({"key": key, "text": normalize_text(text), "rule": rule}, ensure_ascii=False) + "\n"
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as file:
                fcntl.flock(file, fcntl.LOCK_EX)
                file.write(line)
        except OSError:
            logger.exception("Could not write rule cache")
