"""S2 검출 설정. 모델 파일은 Git 밖(data/artifacts)에 두고 경로만 config/s2_detection.yaml에 적는다.
환경 변수 VISION_DETECTION_MODEL이 있으면 YAML의 model 대신 쓴다."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parents[3]
MODEL_ENV = "VISION_DETECTION_MODEL"


@dataclass(frozen=True)
class DetectionConfig:
    # ONNX 경로. 상대 경로는 apps/vision 기준이다. 같은 폴더에 학습 쪽에서 만든 manifest.json이 있어야 한다.
    model: str
    # None이면 manifest 값(학습 평가와 같은 conf 0.25, NMS IoU 0.7)을 쓴다.
    conf: float | None = None
    nms_iou: float | None = None
    # 다른 모델 파일을 잘못 쓰지 않도록 manifest의 sha256과 맞춘다.
    verify_sha256: bool = True


def config_from_dict(data: dict[str, Any]) -> DetectionConfig:
    unknown = set(data) - {f.name for f in fields(DetectionConfig)}
    if unknown:
        raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
    if "model" not in data:
        raise ValueError("detection.model이 필요합니다.")
    model = Path(data["model"]).expanduser()
    config = DetectionConfig(**{**data, "model": str(model if model.is_absolute() else APP_ROOT / model)})
    for name in ("conf", "nms_iou"):
        value = getattr(config, name)
        if value is not None and not 0 < value < 1:
            raise ValueError(f"{name}은 (0, 1) 범위여야 합니다.")
    return config


def load_detection_config(path: str | Path) -> DetectionConfig:
    import yaml  # 지연 import: S1 quality config와 같은 방식

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    data = dict(data.get("detection", data))
    # 비어 있으면 YAML 값을 쓴다. 상대 경로는 YAML과 같이 apps/vision 기준이다.
    if model := os.environ.get(MODEL_ENV, "").strip():
        data["model"] = model
    return config_from_dict(data)
