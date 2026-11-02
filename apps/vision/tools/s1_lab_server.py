"""S1 영상 게이트·S2 검출·S3 타깃 선택·S5 작품 검색 확인용 로컬 서버 (개발 전용).

웹 S1 실험실(/s1-lab.html)이 보낸 프레임에 QualityGate를 그대로 적용하고, 영상 기반 판정 결과를 돌려준다.
/detect는 정지 캡처의 전송 이미지에 S2 검출기(ArtifactDetector)와 S3 타깃 선택(select_target)을 돌려
박스·점수·선택된 타깃의 크롭 영역을 돌려준다. 타깃이 없으면 이후 단계(S5·S6) 없이 NO_ARTWORK가 된다.
타깃이 있으면 크롭을 S5 임베딩으로 작품 DB와 비교해 유사도 상위 작품(matches)과 S6 판정(decision)을 붙인다.
검출 모델(config/s2_detection.yaml의 model)이 없으면 /detect만 꺼지고, 임베딩 모델이 없으면 matches만 빠진다.
Core·gRPC·계약과 무관한 확인 도구이며 127.0.0.1에만 열린다. 프레임은 저장하지 않는다.

실행 (저장소 루트):
    uv run --directory apps/vision --locked python tools/s1_lab_server.py
폰에서 쓰려면 adb reverse tcp:8765 tcp:8765 도 실행한다. 포트는 S1_LAB_PORT로 바꿀 수 있다.
"""

from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from glance_vision.decision import decide, load_catalog, load_decision_config
from glance_vision.detection import ArtifactDetector, load_detection_config
from glance_vision.embedding import ArtworkEmbedder, load_embedding_config
from glance_vision.quality import QualityGate, load_quality_config
from glance_vision.quality.gate import decode_jpeg
from glance_vision.targeting import crop_square, load_targeting_config, select_target

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s1_quality.yaml"
DETECTION_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s2_detection.yaml"
TARGETING_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s3_targeting.yaml"
EMBEDDING_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s5_embedding.yaml"
CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_SESSIONS = 8

config = load_quality_config(CONFIG_PATH)
targeting_config = load_targeting_config(TARGETING_CONFIG_PATH)
decision_config = load_decision_config(CONFIG_DIR / "s6_decision.yaml")
catalog = load_catalog(CONFIG_DIR / "artworks.yaml")
try:
    detector: ArtifactDetector | None = ArtifactDetector(load_detection_config(DETECTION_CONFIG_PATH))
    detector_error = ""
except (FileNotFoundError, ValueError) as error:
    detector, detector_error = None, str(error)
try:
    embedder: ArtworkEmbedder | None = ArtworkEmbedder(load_embedding_config(EMBEDDING_CONFIG_PATH))
    embedder_error = ""
except (FileNotFoundError, ValueError) as error:
    embedder, embedder_error = None, str(error)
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
        detection = ({"model": detector.name, "conf": detector.conf, "nms_iou": detector.nms_iou,
                      "targeting": vars(targeting_config)} if detector else {"error": detector_error})
        embedding = ({"model": embedder.name, "artworks": len(embedder.artwork_keys), "decision": vars(decision_config)}
                     if embedder else {"error": embedder_error})
        self._send(200, {"status": "ok", "config": {"image": vars(config.image), "image_min_response": config.image_min_response},
                         "detection": detection, "embedding": embedding})

    def do_POST(self) -> None:
        url = urlparse(self.path)
        if url.path == "/detect":
            return self._detect()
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

    def _detect(self) -> None:
        if detector is None:
            return self._send(503, {"error": f"검출 모델을 불러오지 못했습니다: {detector_error}"})
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY_BYTES:
            return self._send(413, {"error": "프레임 크기가 유효하지 않습니다."})
        try:
            started = time.perf_counter()
            image = decode_jpeg(self.rfile.read(length))
            height, width = image.shape[:2]
            detections = detector.detect(image)
            detect_ms = (time.perf_counter() - started) * 1000
            result = select_target(detections, width, height, targeting_config)
            matches, embed_ms = None, None
            if result.target is not None and embedder is not None:
                embed_started = time.perf_counter()
                matches = embedder.search(crop_square(image, result.crop_box, targeting_config.pad_value))
                embed_ms = (time.perf_counter() - embed_started) * 1000
            decision = decide(matches, catalog, decision_config) if embedder is not None else None
            elapsed_ms = (time.perf_counter() - started) * 1000
        except ValueError as error:
            return self._send(400, {"error": str(error)})
        # 검출 목록은 신뢰도 순, S3 점수는 같은 순서의 목록으로 돌려준다.
        scores = {id(c.detection): c for c in result.candidates}
        target = result.target
        self._send(200, {
            "model": detector.name,
            "frame": [width, height],
            "detections": [{**d.as_dict(), "centrality": round(scores[id(d)].centrality, 4),
                            "size_weight": round(scores[id(d)].size_weight, 4), "score": round(scores[id(d)].score, 4)}
                           for d in detections],
            "target_index": None if target is None else detections.index(target.detection),
            "crop_box": result.crop_box,
            "outcome": "TARGET" if target else "NO_ARTWORK",
            "matches": None if matches is None else [m.as_dict() for m in matches],
            "decision": None if decision is None else decision.as_dict(),
            "embedding_model": embedder.name if embedder else None,
            "detect_ms": round(detect_ms, 1),
            "embed_ms": None if embed_ms is None else round(embed_ms, 1),
            "elapsed_ms": round(elapsed_ms, 1),
        })

    def log_message(self, format: str, *args) -> None:  # 프레임마다 찍히는 접근 로그는 생략
        pass


def main() -> None:
    port = int(os.environ.get("S1_LAB_PORT", "8765"))
    server = HTTPServer(("127.0.0.1", port), Handler)
    print(f"S1 lab server: http://127.0.0.1:{port} (image gate {vars(config.image)})", flush=True)
    print(f"S2 detection: {detector.name if detector else '꺼짐 - ' + detector_error}", flush=True)
    print(f"S3 targeting: {vars(targeting_config)}", flush=True)
    print(f"S5 embedding: {embedder.name if embedder else '꺼짐 - ' + embedder_error}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
