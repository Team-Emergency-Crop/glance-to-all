"""S1 영상 게이트 확인용 로컬 서버 (개발 전용).

웹 S1 실험실(/s1-lab.html)이 보낸 프레임에 QualityGate를 그대로 적용하고, 영상 기반 판정 결과를 돌려준다.
Core·gRPC·계약과 무관한 확인 도구이며 127.0.0.1에만 열린다. 프레임은 저장하지 않는다.

실행 (저장소 루트):
    uv run --directory apps/vision --locked python tools/s1_lab_server.py
폰에서 쓰려면 adb reverse tcp:8765 tcp:8765 도 실행한다. 포트는 S1_LAB_PORT로 바꿀 수 있다.
"""

from __future__ import annotations

import json
import os
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from glance_vision.quality import QualityGate, load_quality_config

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s1_quality.yaml"
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_SESSIONS = 8

config = load_quality_config(CONFIG_PATH)
# 세션마다 프레임 간 상태가 있으므로 게이트를 따로 둔다. 오래된 세션부터 정리한다.
gates: OrderedDict[str, QualityGate] = OrderedDict()


def gate_for(session: str) -> QualityGate:
    gate = gates.pop(session, None) or QualityGate(config)
    gates[session] = gate
    while len(gates) > MAX_SESSIONS:
        gates.popitem(last=False)
    return gate


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict | None = None) -> None:
        data = json.dumps(body or {}, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # CORS preflight (웹 5173 → 이 서버)
        self._send(204)

    def do_GET(self) -> None:
        if urlparse(self.path).path != "/health":
            return self._send(404, {"error": "not found"})
        self._send(200, {"status": "ok", "config": {"image": vars(config.image), "image_min_response": config.image_min_response}})

    def do_POST(self) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query)
        session = query.get("session", [""])[0]
        if not session:
            return self._send(400, {"error": "session이 필요합니다."})
        if url.path == "/reset":
            gates.pop(session, None)
            return self._send(200, {"status": "reset"})
        if url.path != "/frames":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY_BYTES:
            return self._send(413, {"error": "프레임 크기가 유효하지 않습니다."})
        try:
            t_ms = float(query["t"][0])
            quality = gate_for(session).evaluate_jpeg(self.rfile.read(length), t_ms)
        except (KeyError, ValueError) as error:
            return self._send(400, {"error": str(error)})
        self._send(
            200,
            {
                "t_ms": quality.t_ms,
                "motion_state": quality.motion_state,
                "motion_source": quality.motion_source,
                "image_speed": quality.image_speed,
                "image_response": quality.image_response,
                "sharpness": quality.sharpness,
                "frame": [quality.frame_width, quality.frame_height],
            },
        )

    def log_message(self, format: str, *args) -> None:  # 프레임마다 찍히는 접근 로그는 생략
        pass


def main() -> None:
    port = int(os.environ.get("S1_LAB_PORT", "8765"))
    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"S1 lab server: http://127.0.0.1:{port} (image gate {vars(config.image)})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
