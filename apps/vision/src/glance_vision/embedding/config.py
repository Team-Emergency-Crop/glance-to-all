"""S5 임베딩 설정. 모델·DB 파일은 Git 밖(data/artifacts)에 두고 경로만 config/s5_embedding.yaml에 적는다.
환경 변수 VISION_EMBEDDING_MODEL_DIR이 있으면 YAML의 model_dir 대신 쓴다."""

from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parents[3]
MODEL_DIR_ENV = "VISION_EMBEDDING_MODEL_DIR"


@dataclass(frozen=True)
class EmbeddingConfig:
    # 학습 쪽 export 폴더. embed.onnx·gallery.npy·gallery.json·manifest.json이 함께 있어야 한다.
    # 상대 경로는 apps/vision 기준이다.
    model_dir: str
    # 다른 모델·DB 파일을 잘못 쓰지 않도록 manifest의 sha256과 맞춘다.
    verify_sha256: bool = True
    # 검색 결과로 돌려줄 작품 수(작품별 최고 유사도 순).
    top_k: int = 5


def config_from_dict(data: dict[str, Any]) -> EmbeddingConfig:
    unknown = set(data) - {f.name for f in fields(EmbeddingConfig)}
    if unknown:
        raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
    if "model_dir" not in data:
        raise ValueError("embedding.model_dir이 필요합니다.")
    model_dir = Path(data["model_dir"]).expanduser()
    config = EmbeddingConfig(**{**data, "model_dir": str(model_dir if model_dir.is_absolute() else APP_ROOT / model_dir)})
    if config.top_k < 1:
        raise ValueError("top_k는 1 이상이어야 합니다.")
    return config


def load_embedding_config(path: str | Path) -> EmbeddingConfig:
    import yaml  # 지연 import: S1·S2·S3 설정과 같은 방식

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    data = dict(data.get("embedding", data))
    # 비어 있으면 YAML 값을 쓴다. 상대 경로는 YAML과 같이 apps/vision 기준이다.
    if model_dir := os.environ.get(MODEL_DIR_ENV, "").strip():
        data["model_dir"] = model_dir
    return config_from_dict(data)
