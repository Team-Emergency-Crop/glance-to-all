"""Real transport checks only. Requires running dev.py and Core's environment."""
import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from websockets.asyncio.client import connect

PORT = os.getenv("CORE_PORT", "8000")
BASE = f"http://127.0.0.1:{PORT}"


def get(path: str):
    with urlopen(BASE + path, timeout=5) as response:
        return json.load(response)


def expect_http_error(request: Request, expected: int):
    try:
        urlopen(request, timeout=5)
    except HTTPError as error:
        assert error.code == expected, (error.code, error.read().decode())
    else:
        raise AssertionError(f"expected HTTP {expected}")


async def main() -> None:
    assert get("/api/health")["mode"] == "scaffold"
    status = get("/api/vision/status")
    assert status["transport"] == "SERVING" and not status["recognition_ready"]
    expect_http_error(Request(BASE + "/api/ready"), 503)
    async with connect(f"ws://127.0.0.1:{PORT}/ws/session", open_timeout=5) as ws:
        created = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert created["type"] == "session.created"
        session_id = created["session_id"]
        await ws.send(json.dumps({"type": "ping", "request_id": "smoke-1"}))
        pong = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert pong["type"] == "pong" and pong["session_id"] == session_id
        assert pong["request_id"] == "smoke-1"
        await ws.send(json.dumps({"type": "speech.started"}))
        assert json.loads(await asyncio.wait_for(ws.recv(), 5))["code"] == "UNSUPPORTED_EVENT"
        request = Request(
            BASE + f"/api/sessions/{session_id}/frames?frame_seq=0",
            data=b"\xff\xd8\xff\xd9", headers={"Content-Type": "image/jpeg"}, method="POST"
        )
        expect_http_error(request, 501)
    # Allow the server event loop to handle the WebSocket close before checking cleanup.
    for attempt in range(20):
        try:
            request.full_url = BASE + f"/api/sessions/{session_id}/frames?frame_seq=1"
            with urlopen(request, timeout=5):
                raise AssertionError("closed session accepted a frame")
        except HTTPError as error:
            if error.code == 404:
                break
            assert error.code == 501
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("session was not removed after disconnect")
    print("PASS: HTTP health, gRPC transport, WebSocket ping/invalid event, UNIMPLEMENTED recognition, session cleanup")


if __name__ == "__main__":
    asyncio.run(main())
