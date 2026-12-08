"""Vision 인식 파이프라인: 정지 프레임 JPEG 1장 → S2 검출 → S3 중앙 타깃·크롭 → S5 임베딩 검색 → S6 판정.

프레임 사이 상태는 두지 않는다. 같은 작품의 확정·해제는 Core ArtworkTracker가 한다.
S1(흔들림·정지 판정)은 웹이 정지 캡처로 처리한 뒤 보낸다. 모델·설정 경로는 config/*.yaml에 있고
모델 파일(data/artifacts)이 없으면 load()가 실패하며, gRPC 서버는 인식 미구현(UNIMPLEMENTED)으로 응답한다.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from glance.v1 import common_pb2, vision_pb2
from glance_vision.decision import (
    NO_ARTWORK,
    RECOGNIZED,
    UNCERTAIN,
    UNKNOWN,
    Decision,
    decide,
    load_catalog,
    load_decision_config,
)
from glance_vision.detection import ArtifactDetector, load_detection_config
from glance_vision.embedding import ArtworkEmbedder, load_embedding_config
from glance_vision.quality.gate import decode_jpeg
from glance_vision.targeting import crop_square, load_targeting_config, select_target

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
OUTCOMES = {
    RECOGNIZED: vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
    UNCERTAIN: vision_pb2.RECOGNITION_OUTCOME_UNCERTAIN,
    UNKNOWN: vision_pb2.RECOGNITION_OUTCOME_UNKNOWN,
    NO_ARTWORK: vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK,
}
log = logging.getLogger(__name__)


TIMING_METADATA_KEY = "vision-timing"
TIMING_STAGES = ("decode", "detect", "embed", "decide", "total")
# S3가 고른 대상 박스(화면 비율 0~1, x1,y1,x2,y2,conf). 시연 화면(/live) 표시용이라 timing처럼 trailing metadata로 보낸다.
TARGET_METADATA_KEY = "vision-target"


@dataclass(frozen=True)
class FrameResult:
    decision: Decision
    detections: int
    # 단계별 처리 시간(ms). decode=JPEG 디코드, detect=S2, embed=S3 크롭+S5 검색, decide=S6, total=process() 전체.
    timings: dict[str, float]
    # S3 대상 박스(화면 비율 x1, y1, x2, y2, conf). 대상이 없으면 None.
    target_box: tuple[float, float, float, float, float] | None = None

    @property
    def elapsed_ms(self) -> float:
        return self.timings["total"]


def format_target(box: tuple[float, float, float, float, float] | None) -> str | None:
    """trailing metadata 값. 예: 0.1250,0.2000,0.6000,0.9000,0.912"""
    if box is None:
        return None
    return ",".join(f"{value:.4f}" for value in box[:4]) + f",{box[4]:.3f}"


def format_timings(timings: dict[str, float]) -> str:
    """gRPC trailing metadata 값. 예: decode=2.1;detect=38.0;embed=25.3;decide=0.2;total=66.0"""
    return ";".join(f"{stage}={timings[stage]:.1f}" for stage in TIMING_STAGES if stage in timings)


def parse_timings(text: str) -> dict[str, float]:
    """format_timings의 역변환. 형식이 어긋난 항목은 건너뛴다(개발용 측정값이라 실패시키지 않는다)."""
    timings: dict[str, float] = {}
    for item in text.split(";"):
        stage, _, value = item.partition("=")
        try:
            number = float(value)
        except ValueError:
            continue
        if stage in TIMING_STAGES and number >= 0:
            timings[stage] = number
    return timings


def to_artwork_ref(entry) -> common_pb2.ArtworkRef:
    ref = common_pb2.ArtworkRef(artwork_id=entry.artwork_id)
    if entry.title:
        ref.title = entry.title
    return ref


class VisionPipeline:
    """모델을 한 번 불러와 프레임마다 재사용한다. OpenCV DNN 네트워크는 동시에 쓰지 않도록 잠근다."""

    def __init__(self, config_dir: Path = CONFIG_DIR):
        self.config_dir = config_dir
        self.detector: ArtifactDetector | None = None
        self.lock = threading.Lock()

    def load(self) -> None:
        """모델·설정을 불러온다. 파일이 없거나 해시가 다르면 FileNotFoundError·ValueError."""
        directory = self.config_dir
        # 모두 불러온 뒤에 detector를 넣는다. ready는 detector 유무로 판단하므로 일부만 불러온 상태로 인식하지 않는다.
        detector = ArtifactDetector(load_detection_config(directory / "s2_detection.yaml"))
        self.targeting = load_targeting_config(directory / "s3_targeting.yaml")
        self.embedder = ArtworkEmbedder(load_embedding_config(directory / "s5_embedding.yaml"))
        self.decision = load_decision_config(directory / "s6_decision.yaml")
        self.catalog = load_catalog(directory / "artworks.yaml")
        missing = sorted(set(self.embedder.artwork_keys) - set(self.catalog))
        if missing:
            log.warning("카탈로그에 없는 작품 키(UNKNOWN 처리): %s", missing)
        if self.decision.embedding_model and self.decision.embedding_model != self.embedder.name:
            log.warning("S6 기준값은 %s용인데 %s가 로드됨", self.decision.embedding_model, self.embedder.name)
        self.model_version = f"{detector.name}+{self.embedder.name}"
        self.detector = detector

    @property
    def ready(self) -> bool:
        return self.detector is not None

    def process(self, image: bytes) -> FrameResult:
        """JPEG 바이트 → 판정. 디코딩 실패는 ValueError."""
        if not self.ready:
            raise NotImplementedError("Vision 모델을 불러오지 못했습니다.")
        started = time.perf_counter()
        marks = [started]

        def lap() -> float:
            marks.append(time.perf_counter())
            return (marks[-1] - marks[-2]) * 1000

        frame = decode_jpeg(image)
        height, width = frame.shape[:2]
        timings = {"decode": lap()}
        with self.lock:
            marks.append(time.perf_counter())  # 잠금 대기는 어느 단계에도 넣지 않고 total에만 들어간다.
            detections = self.detector.detect(frame)
            timings["detect"] = lap()
            target = select_target(detections, width, height, self.targeting)
            matches = None
            if target.target is not None:
                matches = self.embedder.search(crop_square(frame, target.crop_box, self.targeting.pad_value))
            timings["embed"] = lap()
            decision = decide(matches, self.catalog, self.decision)
            timings["decide"] = lap()
        timings["total"] = (time.perf_counter() - started) * 1000
        box = None
        if target.target is not None:
            d = target.target.detection
            clip = lambda value, size: min(1.0, max(0.0, value / size))  # noqa: E731
            box = (clip(d.x1, width), clip(d.y1, height), clip(d.x2, width), clip(d.y2, height), float(d.conf))
        return FrameResult(decision, len(detections), timings, box)

    def recognize(self, request: vision_pb2.RecognizeFrameRequest) -> vision_pb2.RecognizeFrameResponse:
        return self.recognize_with_timings(request)[0]

    def recognize_with_timings(
        self, request: vision_pb2.RecognizeFrameRequest,
    ) -> tuple[vision_pb2.RecognizeFrameResponse, dict[str, float]]:
        """응답과 단계별 시간. 시간은 proto 계약이 아니라 gRPC trailing metadata로 Core에 알린다."""
        response, timings, _ = self.recognize_with_details(request)
        return response, timings

    def recognize_with_details(
        self, request: vision_pb2.RecognizeFrameRequest,
    ) -> tuple[vision_pb2.RecognizeFrameResponse, dict[str, float], tuple[float, float, float, float, float] | None]:
        """응답, 단계별 시간, S3 대상 박스. 시간·박스는 trailing metadata로 Core에 알린다."""
        result = self.process(request.image)
        decision = result.decision
        response = vision_pb2.RecognizeFrameResponse(
            metadata=request.metadata, frame_seq=request.frame_seq, outcome=OUTCOMES[decision.outcome],
            model_version=self.model_version,
            candidates=[vision_pb2.ArtworkCandidate(artwork=to_artwork_ref(entry), similarity_score=score)
                        for entry, score in decision.candidates],
        )
        if decision.selected is not None:
            response.selected_artwork.CopyFrom(to_artwork_ref(decision.selected))
        top = decision.top
        log.info("frame session=%s seq=%d outcome=%s reason=%s top=%s score=%s margin=%s detections=%d %.0fms (%s)",
                 request.metadata.session_id, request.frame_seq, decision.outcome, decision.reason,
                 top.artwork_key if top else "-", f"{top.score:.3f}" if top else "-",
                 f"{decision.margin:.3f}" if decision.margin is not None else "-", result.detections, result.elapsed_ms,
                 format_timings(result.timings))
        return response, result.timings, result.target_box
