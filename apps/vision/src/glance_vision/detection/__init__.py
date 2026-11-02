"""S2 작품 검출: 학습한 ONNX 검출기(artifact 한 클래스)를 OpenCV DNN으로 실행한다."""

from glance_vision.detection.config import DetectionConfig, load_detection_config
from glance_vision.detection.detector import (
    ArtifactDetector,
    Detection,
    Letterbox,
    closest_to_center,
    decode_output,
    letterbox,
)

__all__ = [
    "ArtifactDetector",
    "Detection",
    "DetectionConfig",
    "Letterbox",
    "closest_to_center",
    "decode_output",
    "letterbox",
    "load_detection_config",
]
