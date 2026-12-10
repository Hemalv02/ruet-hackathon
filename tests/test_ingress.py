import asyncio
import json
from pathlib import Path

from httpx2 import ASGITransport, AsyncClient
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.exchanges import ExchangeLog, ExchangeMiddleware
from app.ingress import DecideIngressMiddleware


def test_ingress_authorizes_decide_without_gating_health() -> None:
    async def run() -> None:
        async def endpoint(scope, receive, send) -> None:
            assert scope["path"] == "/health" or await Request(scope, receive).body() == b"{}"
            response = JSONResponse({"status": "ok"})
            await response(scope, receive, send)

        app = DecideIngressMiddleware(
            endpoint, auth_token="test-token", max_body_bytes=1024, body_timeout_seconds=1, max_in_flight=1
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/health")).json() == {"status": "ok"}
            unauthenticated = await client.post("/decide", content=b"{}")
            assert unauthenticated.status_code == 401
            assert unauthenticated.json() == {"error": "UNAUTHORIZED"}
            assert unauthenticated.headers["www-authenticate"] == "Bearer"
            accepted = await client.post("/decide", content=b"{}", headers={"Authorization": "Bearer test-token"})
            assert accepted.status_code == 200

    asyncio.run(run())


def test_ingress_limits_declared_and_streaming_bodies_and_releases_admission() -> None:
    async def run() -> None:
        delivered = []

        async def endpoint(scope, receive, send) -> None:
            delivered.append(await Request(scope, receive).body())
            response = JSONResponse({"status": "ok"})
            await response(scope, receive, send)

        async def stream():
            yield b"123"
            yield b"45"

        async def stalled():
            await asyncio.Event().wait()
            yield b""

        app = DecideIngressMiddleware(
            endpoint, auth_token="", max_body_bytes=4, body_timeout_seconds=0.05, max_in_flight=1
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            declared = await client.post("/decide", content=b"12345")
            streamed = await client.post("/decide", content=stream())
            delayed = await client.post("/decide", content=stalled())
            valid = await client.post("/decide", content=b"1234")
            assert declared.status_code == streamed.status_code == 413
            assert declared.json() == streamed.json() == {"error": "REQUEST_TOO_LARGE"}
            assert (delayed.status_code, delayed.json()) == (408, {"error": "REQUEST_TIMEOUT"})
            assert valid.status_code == 200
            assert delivered == [b"1234"]

    asyncio.run(run())


def test_ingress_bounds_admission_while_giving_health_its_own_path() -> None:
    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def endpoint(scope, receive, send) -> None:
            if scope["path"] == "/decide":
                assert scope["state"]["ingress_arrived_at"] <= asyncio.get_running_loop().time()
                started.set()
                await release.wait()
            response = JSONResponse({"status": "ok"})
            await response(scope, receive, send)

        app = DecideIngressMiddleware(
            endpoint, auth_token="", max_body_bytes=1024, body_timeout_seconds=1, max_in_flight=1
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            admitted = asyncio.create_task(client.post("/decide", content=b"{}"))
            await started.wait()
            rejected = await client.post("/decide", content=b"{}")
            assert (rejected.status_code, rejected.json()) == (503, {"error": "SERVICE_BUSY"})
            assert (await client.get("/health")).json() == {"status": "ok"}
            release.set()
            assert (await admitted).status_code == 200
            assert (await client.post("/decide", content=b"{}")).status_code == 200

    asyncio.run(run())


def test_exchange_logging_defaults_to_metadata_and_rotates_full_capture(tmp_path: Path) -> None:
    async def record(path: Path, capture_bodies: bool, count: int) -> None:
        async def endpoint(scope, receive, send) -> None:
            await Request(scope, receive).body()
            response = JSONResponse({"status": "ok"})
            await response(scope, receive, send)

        log = ExchangeLog(path, max_bytes=4096, backups=2)
        app = ExchangeMiddleware(
            DecideIngressMiddleware(
                endpoint, auth_token="test-token", max_body_bytes=4096, body_timeout_seconds=1, max_in_flight=2
            ),
            log,
            body_capture_limit=4096 if capture_bodies else 0,
        )
        async with log.running():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                for index in range(count):
                    response = await client.post(
                        "/decide?secret=query-marker",
                        headers={"Authorization": "Bearer test-token"},
                        json={"index": index, "note": "a" * 3200},
                    )
                    assert response.status_code == 200
                    assert response.headers["x-request-id"]

    metadata_path = tmp_path / "metadata.jsonl"
    full_path = tmp_path / "full.jsonl"
    asyncio.run(record(metadata_path, False, 1))
    asyncio.run(record(full_path, True, 6))

    metadata_text = metadata_path.read_text()
    metadata = json.loads(metadata_text)
    assert "body" not in metadata["request"]
    assert "body" not in metadata["response"]
    assert "test-token" not in metadata_text and "query-marker" not in metadata_text

    assert not full_path.with_suffix(".jsonl.3").exists()
    for version in range(3):
        path = full_path.with_suffix(f".jsonl.{version}") if version else full_path
        assert path.stat().st_size <= 4096
        log_text = path.read_text()
        assert "test-token" not in log_text and "query-marker" not in log_text
        full = json.loads(log_text)
        assert json.loads(full["request"]["body"])["index"] == 5 - version
        assert json.loads(full["response"]["body"]) == {"status": "ok"}
