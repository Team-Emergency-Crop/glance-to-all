"""Real transport checks only. Run in Core's environment against Core or Web."""
import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect

PORT = os.getenv("CORE_PORT", "8000")
BASE = os.getenv("SMOKE_BASE_URL", f"http://127.0.0.1:{PORT}").rstrip("/")
parsed = urlsplit(BASE)
WS_BASE = urlunsplit(("wss" if parsed.scheme == "https" else "ws", parsed.netloc, parsed.path, "", ""))
EXPECT_MODELS = os.getenv("SMOKE_EXPECT_VISION_MODELS") == "1"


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
    if os.getenv("SMOKE_CHECK_WEB") == "1":
        for path in ["/", "/audio-lab.html", "/capture-lab.html"]:
            with urlopen(BASE + path, timeout=5) as response:
                assert response.headers.get_content_type() == "text/html", path
        for filename in ["silero_vad_v5.onnx", "vad.worklet.bundle.min.js", "ort-wasm-simd-threaded.mjs", "ort-wasm-simd-threaded.wasm"]:
            request = Request(BASE + "/vad/" + filename, method="HEAD")
            with urlopen(request, timeout=5) as response:
                assert response.headers.get_content_type() != "text/html", filename
                assert int(response.headers["Content-Length"]) > 0, filename
                if filename.endswith(".wasm"):
                    assert response.headers.get_content_type() == "application/wasm"
    assert get("/api/health")["mode"] == "scaffold"
    status = get("/api/vision/status")
    assert status["transport"] == "SERVING" and not status["recognition_ready"]
    expect_http_error(Request(BASE + "/api/ready"), 503)
    async with connect(f"{WS_BASE}/ws/session", open_timeout=5) as ws:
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
        # With models loaded, the intentionally invalid JPEG reaches image validation.
        expect_http_error(request, 422 if EXPECT_MODELS else 501)
    # Allow the server event loop to handle the WebSocket close before checking cleanup.
    for attempt in range(20):
        try:
            request.full_url = BASE + f"/api/sessions/{session_id}/frames?frame_seq=1"
            with urlopen(request, timeout=5):
                raise AssertionError("closed session accepted a frame")
        except HTTPError as error:
            if error.code == 404:
                break
            assert error.code == (422 if EXPECT_MODELS else 501)
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("session was not removed after disconnect")
    if os.getenv("SMOKE_CHECK_WEB") == "1":
        print("PASS: Web pages and VAD assets")
    print("PASS: HTTP health, gRPC transport, WebSocket ping/invalid event, frame rejection, session cleanup")


if __name__ == "__main__":
    asyncio.run(main())
