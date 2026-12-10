import asyncio
import base64
import fcntl
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.ingress import route_path

logger = logging.getLogger(__name__)

Capture = tuple[dict[str, Any], bytes | None, bytearray | None]


class ExchangeLog:
    def __init__(self, path: Path, *, max_bytes: int, backups: int) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.backups = backups
        self._queue: asyncio.Queue[Capture | None] | None = None
        self._dropped = 0

    def _backup_path(self, version: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{version}")

    @staticmethod
    def _open(path: Path) -> int:
        return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)

    def _prepare(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(self._open(self.path), "ab") as file:
            os.fchmod(file.fileno(), 0o600)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        try:
            await asyncio.to_thread(self._prepare)
        except OSError:
            logger.exception("Could not initialize HTTP exchange logging")
            yield
            return

        queue: asyncio.Queue[Capture | None] = asyncio.Queue(maxsize=64)
        self._queue = queue
        self._dropped = 0
        writer = asyncio.create_task(self._write(queue))
        try:
            yield
        finally:
            self._queue = None
            await queue.put(None)
            await writer

    def record(
        self, entry: dict[str, Any], request_body: bytes | None, response_body: bytearray | None
    ) -> None:
        if self._queue is None:
            return
        try:
            self._queue.put_nowait((entry, request_body, response_body))
        except asyncio.QueueFull:
            if self._dropped == 0:
                logger.warning("HTTP exchange logging queue is full")
            self._dropped += 1

    async def _write(self, queue: asyncio.Queue[Capture | None]) -> None:
        while (capture := await queue.get()) is not None:
            try:
                await asyncio.to_thread(self._append, *capture)
            except OSError:
                logger.exception("Could not write HTTP exchange")

    def _append(
        self, entry: dict[str, Any], request_body: bytes | None, response_body: bytearray | None
    ) -> None:
        request = entry["request"]
        response = entry["response"]
        if request_body is not None:
            request.update(body_data(request_body))
        if response_body is not None:
            response.update(body_data(response_body))
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
        if len(line) > self.max_bytes:
            for side in (request, response):
                side.pop("body", None)
                if side.pop("body_encoding", None) is not None:
                    side["body_omitted"] = True
            line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
        if len(line) > self.max_bytes:
            return

        lock_path = self.path.with_name(f"{self.path.name}.lock")
        with os.fdopen(self._open(lock_path), "ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.path.exists() and self.path.stat().st_size + len(line) > self.max_bytes:
                for version in range(self.backups, 0, -1):
                    source = self.path if version == 1 else self._backup_path(version - 1)
                    try:
                        source.replace(self._backup_path(version))
                    except FileNotFoundError:
                        pass
            with os.fdopen(self._open(self.path), "ab") as file:
                file.write(line)


def body_data(body: bytes | bytearray) -> dict[str, str]:
    try:
        return {"body": body.decode(), "body_encoding": "utf-8"}
    except UnicodeDecodeError:
        return {"body": base64.b64encode(body).decode("ascii"), "body_encoding": "base64"}


class ExchangeMiddleware:
    def __init__(
        self, app: ASGIApp, exchange_log: ExchangeLog | None, *, body_capture_limit: int = 0
    ) -> None:
        self.app = app
        self.exchange_log = exchange_log
        self.body_capture_limit = body_capture_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        timestamp = datetime.now(UTC).isoformat()
        started = perf_counter()
        request_id = uuid4().hex
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        method = scope["method"]
        path = route_path(scope)
        if path not in {"/decide", "/health"}:
            path = "<other>"
        capture_bodies = (
            self.exchange_log is not None and self.body_capture_limit > 0 and method == "POST" and path == "/decide"
        )
        response_body = bytearray() if capture_bodies else None
        response_size = 0
        response_content_type = None
        status = None
        complete = False

        async def send_with_metadata(message: Message) -> None:
            nonlocal status, response_content_type, complete, response_size, response_body
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": list(message.get("headers", []))}
                headers = MutableHeaders(raw=message["headers"])
                headers["x-request-id"] = request_id
                response_content_type = headers.get("content-type")
            await send(message)
            if message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                response_size += len(chunk)
                if response_body is not None:
                    if response_size <= self.body_capture_limit:
                        response_body.extend(chunk)
                    else:
                        response_body = None
                complete = not message.get("more_body", False)

        try:
            await self.app(scope, receive, send_with_metadata)
        finally:
            fields = {
                "request_id": request_id,
                "method": method,
                "path": path,
                "status": status,
                "duration_ms": round((perf_counter() - started) * 1000, 2),
                "response_complete": complete,
            }
            level = logging.INFO
            if status is not None and status >= 500:
                level = logging.ERROR
            elif status is None or status >= 400 or not complete:
                level = logging.WARNING
            elif path == "/health" and status == 200:
                level = logging.DEBUG
            logger.log(level, "HTTP request", extra={"fields": fields})

            if self.exchange_log is not None:
                body = state.get("ingress_body")
                entry = {
                    "timestamp": timestamp,
                    "request_id": request_id,
                    "duration_ms": fields["duration_ms"],
                    "request": {
                        "method": method,
                        "path": path,
                        "complete": body is not None or method in {"GET", "HEAD"},
                        "body_bytes": len(body) if body is not None else None,
                    },
                    "response": {
                        "status": status,
                        "complete": complete,
                        "content_type": response_content_type,
                        "body_bytes": response_size,
                    },
                }
                if capture_bodies and response_size > self.body_capture_limit:
                    entry["response"]["body_omitted"] = True
                self.exchange_log.record(entry, body if capture_bodies else None, response_body)
