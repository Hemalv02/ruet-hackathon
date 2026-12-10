from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


def replay(base_url: str) -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures" / "night_0.json").read_text())
    auth_token = os.getenv("DECIDE_AUTH_TOKEN")

    def request(path: str, payload: bytes | None = None) -> tuple[int, dict[str, Any], float]:
        started = monotonic()
        timeout = 90 if path == "/health" else 8
        headers = {"Content-Type": "application/json"}
        if path == "/decide" and auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        req = Request(base_url.rstrip("/") + path, data=payload, headers=headers)
        try:
            response = urlopen(req, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            status, body = response.code, json.load(response)
        elapsed = monotonic() - started
        if elapsed >= timeout:
            raise ValueError(f"{path} exceeded {timeout} seconds ({elapsed:.2f}s)")
        return status, body, elapsed

    status, body, elapsed = request("/health")
    if (status, body) != (200, {"status": "ok"}):
        raise ValueError(f"Unexpected /health response {status} {body!r}")
    print(f"GET /health returned {status} in {elapsed:.2f}s")

    session_id = f"NIGHT0-{uuid4().hex}"
    deliveries = {item["event"]["seq"]: item for item in fixture["deliveries"]}

    def deliver(seq: int, delay: float = 0.0) -> tuple[int, dict[str, Any]]:
        if delay:
            sleep(delay)
        delivery = deliveries[seq]
        payload = json.dumps({**delivery["event"], "session_id": session_id}).encode()
        status, body, elapsed = request("/decide", payload)
        expected = {key: value for key, value in delivery["body"].items() if key != "explanation"}
        actual = {key: value for key, value in body.items() if key != "explanation"}
        if (status, actual) != (delivery["status"], expected):
            raise ValueError(f"seq {seq} expected {delivery['status']} {expected!r}, received {status} {body!r}")
        if "explanation" in delivery["body"] and not (isinstance(body.get("explanation"), str) and body["explanation"]):
            raise ValueError(f"seq {seq} is missing its money explanation")
        print(f"seq {seq} {delivery['event']['type']} returned {status} {body['decision']} in {elapsed:.2f}s")
        return status, body

    replies: dict[int, tuple[int, dict[str, Any]]] = {}
    with ThreadPoolExecutor() as executor:
        for seq, delivery in deliveries.items():
            if seq in replies:
                continue
            if delivery["wave"] != "ooo":
                replies[seq] = deliver(seq)
                continue
            order = fixture["waves"][delivery["block"]]["order"]
            pending = {member: executor.submit(deliver, member, i * 0.05) for i, member in enumerate(order)}
            replies.update((member, future.result()) for member, future in pending.items())

    if deliver(6) != replies[6]:
        raise ValueError("Duplicate of seq 6 differs from its stored response")
    status, body, _ = request("/decide", b"{")
    if (status, body) != (400, {"error": "MALFORMED_JSON"}):
        raise ValueError(f"Unexpected malformed-JSON response {status} {body!r}")
    print("Night 0, post-end duplicate, and malformed JSON passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Replay the Night 0 fixture over HTTP")
    parser.add_argument("base_url")
    replay(parser.parse_args().base_url)
