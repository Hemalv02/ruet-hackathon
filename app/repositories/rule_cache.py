from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
from collections import OrderedDict
from pathlib import Path
from typing import Any, Protocol

from app.schemas.rules import parse_compiled_rule

logger = logging.getLogger(__name__)
MAX_CACHE_ENTRIES = 4_096
MAX_CACHE_FILE_BYTES = 16 * 1024 * 1024


class RuleCacheRepository(Protocol):
    def get(self, text: str) -> dict[str, Any] | None: ...

    async def save(self, text: str, rule: dict[str, Any]) -> None: ...


class InMemoryRuleCache:
    def __init__(self, namespace: str, max_entries: int = MAX_CACHE_ENTRIES) -> None:
        self.namespace = namespace
        self.max_entries = max_entries
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def key(self, text: str) -> str:
        return hashlib.sha256(f"{self.namespace}\n{text}".encode()).hexdigest()

    def get(self, text: str) -> dict[str, Any] | None:
        key = self.key(text)
        rule = self._entries.get(key)
        if rule is not None:
            self._entries.move_to_end(key)
        return rule

    def put(self, text: str, rule: dict[str, Any]) -> None:
        self._store(self.key(text), rule)

    async def save(self, text: str, rule: dict[str, Any]) -> None:
        self.put(text, rule)

    def _store(self, key: str, rule: dict[str, Any]) -> None:
        self._entries[key] = rule
        self._entries.move_to_end(key)
        if len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)


class FileRuleCache(InMemoryRuleCache):
    def __init__(
        self,
        namespace: str,
        path: Path,
        max_entries: int = MAX_CACHE_ENTRIES,
        max_file_bytes: int = MAX_CACHE_FILE_BYTES,
    ) -> None:
        super().__init__(namespace, max_entries)
        self.path = path
        self.max_file_bytes = max_file_bytes
        self._writer = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        try:
            with self.path.open("rb") as file:
                start = max(0, os.fstat(file.fileno()).st_size - self.max_file_bytes)
                file.seek(start)
                data = file.read(self.max_file_bytes)
                if start and os.pread(file.fileno(), 1, start - 1) != b"\n":
                    data = data.partition(b"\n")[2]
                for line in data.splitlines():
                    try:
                        entry = json.loads(line)
                        text, key, rule = entry["text"], entry["key"], entry["rule"]
                        if not isinstance(text, str) or key != self.key(text) or not isinstance(rule, dict):
                            continue
                        parse_compiled_rule(rule, "_")
                        self._store(key, rule)
                    except (ValueError, KeyError, TypeError, RecursionError):
                        continue
        except FileNotFoundError:
            return
        except OSError:
            logger.exception("Could not read rule cache")

    def put(self, text: str, rule: dict[str, Any]) -> None:
        key = self.key(text)
        changed = self._entries.get(key) != rule
        self._store(key, rule)
        if changed:
            self._append(key, text, rule)

    async def save(self, text: str, rule: dict[str, Any]) -> None:
        key = self.key(text)
        changed = self._entries.get(key) != rule
        self._store(key, rule)
        if changed:
            async with self._writer:
                await asyncio.to_thread(self._append, key, text, rule)

    def _append(self, key: str, text: str, rule: dict[str, Any]) -> None:
        line = (json.dumps({"key": key, "text": text, "rule": rule}) + "\n").encode()
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as file:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                size = os.fstat(file.fileno()).st_size
                if size and os.pread(fd, 1, size - 1) != b"\n":
                    line = b"\n" + line
                if size + len(line) <= self.max_file_bytes:
                    file.write(line)
        except OSError:
            logger.exception("Could not write rule cache")
