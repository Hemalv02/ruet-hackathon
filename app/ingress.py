import asyncio
import hmac

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def route_path(scope: Scope) -> str:
    path = scope["path"]
    root_path = scope.get("root_path", "").rstrip("/")
    if root_path and path.startswith(f"{root_path}/"):
        return path[len(root_path) :]
    return path


class BodyTooLarge(Exception):
    pass


class DecideIngressMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_token: str,
        max_body_bytes: int,
        body_timeout_seconds: float,
        max_in_flight: int,
    ) -> None:
        self.app = app
        self.auth_token = auth_token.encode()
        self.max_body_bytes = max_body_bytes
        self.body_timeout_seconds = body_timeout_seconds
        self.max_in_flight = max_in_flight
        self._in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or route_path(scope) != "/decide":
            await self.app(scope, receive, send)
            return

        arrived = asyncio.get_running_loop().time()
        state = scope.setdefault("state", {})
        state["ingress_arrived_at"] = arrived
        if self.auth_token and not self._authorized(scope):
            response = JSONResponse(
                {"error": "UNAUTHORIZED"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await response(scope, receive, send)
            return
        if self._in_flight >= self.max_in_flight:
            await JSONResponse({"error": "SERVICE_BUSY"}, status_code=503)(scope, receive, send)
            return

        self._in_flight += 1
        try:
            try:
                length = Headers(scope=scope).get("content-length")
                if length is not None and int(length) > self.max_body_bytes:
                    raise BodyTooLarge
                async with asyncio.timeout_at(arrived + self.body_timeout_seconds):
                    body = await self._read_body(receive)
            except ValueError:
                await JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)(scope, receive, send)
                return
            except BodyTooLarge:
                await JSONResponse({"error": "REQUEST_TOO_LARGE"}, status_code=413)(scope, receive, send)
                return
            except TimeoutError:
                await JSONResponse({"error": "REQUEST_TIMEOUT"}, status_code=408)(scope, receive, send)
                return
            if body is None:
                return

            state["ingress_body"] = body
            replayed = False

            async def replay_body() -> Message:
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}

            await self.app(scope, replay_body, send)
        finally:
            self._in_flight -= 1

    def _authorized(self, scope: Scope) -> bool:
        credentials = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
        if len(credentials) != 1:
            return False
        scheme, _, value = credentials[0].partition(b" ")
        return scheme.lower() == b"bearer" and hmac.compare_digest(value, self.auth_token)

    async def _read_body(self, receive: Receive) -> bytes | None:
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_body_bytes:
                raise BodyTooLarge
            if not message.get("more_body", False) and not body:
                return chunk
            body.extend(chunk)
            if not message.get("more_body", False):
                return bytes(body)
