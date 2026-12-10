import asyncio
import base64
import fcntl
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)


class ExchangeLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def prepare(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(self.open_for_append())

    def open_for_append(self) -> int:
        return os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def append(self, entry: dict) -> None:
        line = (json.dumps(entry, separators=(",", ":")) + "\n").encode()
        with os.fdopen(self.open_for_append(), "ab") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            file.write(line)


def body_data(body: bytes | bytearray) -> dict[str, str]:
    try:
        return {"body": body.decode(), "body_encoding": "utf-8"}
    except UnicodeDecodeError:
        return {"body": base64.b64encode(body).decode("ascii"), "body_encoding": "base64"}


class ExchangeMiddleware:
    def __init__(self, app: ASGIApp, exchange_log: ExchangeLog | None) -> None:
        self.app = app
        self.exchange_log = exchange_log

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        timestamp = datetime.now(UTC).isoformat()
        started = perf_counter()
        request_id = uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope["method"]
        path = scope["path"]
        request_body = bytearray()
        request_complete = False
        response_body = bytearray()
        response_content_type = None
        status = None
        complete = False

        async def capture_response(message: Message) -> None:
            nonlocal status, response_content_type, complete
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": list(message.get("headers", []))}
                headers = MutableHeaders(raw=message["headers"])
                headers["x-request-id"] = request_id
                response_content_type = headers.get("content-type")
            await send(message)
            if message["type"] == "http.response.body":
                if self.exchange_log is not None and method != "HEAD":
                    response_body.extend(message.get("body", b""))
                complete = not message.get("more_body", False)

        try:
            if self.exchange_log is None:
                await self.app(scope, receive, capture_response)
            else:
                request = Request(scope, receive=receive)
                async for chunk in request.stream():
                    request_body.extend(chunk)
                request_complete = True
                replayed = False

                async def replay_request() -> Message:
                    nonlocal replayed
                    if replayed:
                        return await receive()
                    replayed = True
                    return {"type": "http.request", "body": bytes(request_body), "more_body": False}

                await self.app(scope, replay_request, capture_response)
        except ClientDisconnect:
            if request_complete or self.exchange_log is None:
                raise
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
                entry = {
                    "timestamp": timestamp,
                    "request_id": request_id,
                    "duration_ms": fields["duration_ms"],
                    "request": {
                        "method": method,
                        "path": path,
                        "query": scope["query_string"].decode("ascii", errors="backslashreplace"),
                        "complete": request_complete,
                        "content_type": Headers(scope=scope).get("content-type"),
                        **body_data(request_body),
                    },
                    "response": {
                        "status": status,
                        "complete": complete,
                        "content_type": response_content_type,
                        **body_data(response_body),
                    },
                }
                try:
                    await asyncio.to_thread(self.exchange_log.append, entry)
                except OSError:
                    logger.exception("Could not write HTTP exchange", extra={"fields": fields})
