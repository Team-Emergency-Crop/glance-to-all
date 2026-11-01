"""S2 작품 검출: 학습한 YOLO ONNX(`artifact` 한 클래스)를 OpenCV DNN으로 CPU에서 돌린다.

전처리·후처리는 학습 평가(ultralytics)와 같게 맞춘다.
letterbox(회색 114로 정사각 채움) → RGB 0~1 → 후보별 cx, cy, w, h, score → conf 필터 → NMS → 원본 좌표.
내보낸 ONNX에는 NMS가 없으므로(manifest `output.end2end`가 false) 여기서 한다.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from glance_vision.detection.config import DetectionConfig
from glance_vision.quality.gate import decode_jpeg

PAD_VALUE = (114, 114, 114)


@dataclass(frozen=True)
class Detection:
    """입력 이미지 픽셀 좌표의 박스와 신뢰도."""

    x1: float
    y1: float
    x2: float
    y2: float
    conf: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2

    def as_dict(self) -> dict:
        return {"box": [round(v, 1) for v in (self.x1, self.y1, self.x2, self.y2)], "conf": round(self.conf, 4)}


@dataclass(frozen=True)
class Letterbox:
    scale: float
    pad_x: int
    pad_y: int


def letterbox(image: np.ndarray, size: int) -> tuple[np.ndarray, Letterbox]:
    """긴 변을 size에 맞춰 줄이고 남는 곳을 회색으로 채운다(ultralytics LetterBox, auto=False와 같은 반올림)."""
    height, width = image.shape[:2]
    scale = min(size / height, size / width)
    new_w, new_h = round(width * scale), round(height * scale)
    pad_w, pad_h = (size - new_w) / 2, (size - new_h) / 2
    top, bottom = round(pad_h - 0.1), round(pad_h + 0.1)
    left, right = round(pad_w - 0.1), round(pad_w + 0.1)
    if (new_w, new_h) != (width, height):
        image = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    canvas = cv2.copyMakeBorder(image, top, bottom, left, right, cv2.BORDER_CONSTANT, value=PAD_VALUE)
    return canvas, Letterbox(scale, left, top)


def decode_output(output: np.ndarray, box: Letterbox, width: int, height: int,
                  conf: float, nms_iou: float) -> list[Detection]:
    """[1, 4+클래스 수, 후보] 출력 → 신뢰도 내림차순 Detection 목록(원본 좌표, 화면 안으로 자름)."""
    pred = output.reshape(output.shape[-2], output.shape[-1]).T
    scores = pred[:, 4:].max(axis=1)
    keep = scores >= conf
    pred, scores = pred[keep], scores[keep]
    if not len(pred):
        return []
    xywh = np.column_stack([pred[:, 0] - pred[:, 2] / 2, pred[:, 1] - pred[:, 3] / 2, pred[:, 2], pred[:, 3]])
    indices = np.array(cv2.dnn.NMSBoxes(xywh.tolist(), scores.tolist(), conf, nms_iou)).reshape(-1)
    detections = []
    for i in indices:
        x, y, w, h = xywh[i]
        x1 = min(max((x - box.pad_x) / box.scale, 0.0), width)
        y1 = min(max((y - box.pad_y) / box.scale, 0.0), height)
        x2 = min(max((x + w - box.pad_x) / box.scale, 0.0), width)
        y2 = min(max((y + h - box.pad_y) / box.scale, 0.0), height)
        detections.append(Detection(float(x1), float(y1), float(x2), float(y2), float(scores[i])))
    return sorted(detections, key=lambda d: -d.conf)


def closest_to_center(detections: list[Detection], width: int, height: int) -> Detection | None:
    """화면 중앙에 박스 중심이 가장 가까운 검출. S2 평가의 중앙 타깃 정의와 같다(S3 선택 규칙 전 임시)."""
    return min(detections, key=lambda d: (d.center[0] / width - 0.5) ** 2 + (d.center[1] / height - 0.5) ** 2,
               default=None)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class ArtifactDetector:
    """모델 옆의 manifest.json으로 입력 크기·기본 임계값을 읽고 sha256으로 파일을 확인한다."""

    def __init__(self, config: DetectionConfig):
        path = Path(config.model)
        manifest_path = path.with_name("manifest.json")
        if not path.is_file() or not manifest_path.is_file():
            raise FileNotFoundError(f"검출 모델 또는 manifest가 없습니다: {path}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if config.verify_sha256 and _sha256(path) != self.manifest["sha256"]:
            raise ValueError(f"검출 모델 sha256이 manifest와 다릅니다: {path}")
        if self.manifest["output"].get("end2end"):
            raise ValueError("NMS가 포함된 end2end 출력은 아직 지원하지 않습니다.")
        self.size = int(self.manifest["input"]["shape"][-1])
        self.conf = self.manifest["conf"] if config.conf is None else config.conf
        self.nms_iou = self.manifest["nms_iou"] if config.nms_iou is None else config.nms_iou
        self.net = cv2.dnn.readNetFromONNX(str(path))

    @property
    def name(self) -> str:
        return self.manifest["name"]

    def detect(self, image: np.ndarray) -> list[Detection]:
        """BGR uint8 이미지 → 검출 목록."""
        height, width = image.shape[:2]
        canvas, box = letterbox(image, self.size)
        blob = cv2.dnn.blobFromImage(canvas, 1 / 255.0, swapRB=True)
        self.net.setInput(blob)
        return decode_output(self.net.forward(), box, width, height, self.conf, self.nms_iou)

    def detect_jpeg(self, data: bytes) -> tuple[list[Detection], int, int]:
        image = decode_jpeg(data)
        return self.detect(image), image.shape[1], image.shape[0]
