"""S6 판정 설정과 작품 카탈로그. 기준값은 임베딩 모델마다 다르므로 모델을 바꾸면 tools/s6_eval.py로 다시 정한다."""

from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DecisionConfig:
    # 1위 유사도가 이 값 이상이고 1·2위 차이가 margin 이상이면 RECOGNIZED.
    high: float = 0.8
    margin: float = 0.1
    # 1위 유사도가 이 값 미만이면 목록 밖(UNKNOWN). high와 low 사이 또는 차이 부족은 UNCERTAIN.
    low: float = 0.7
    # 응답 candidates에 넣는 작품 수(카탈로그 ID가 있는 작품만).
    candidates: int = 3
    # 이 기준값을 정한 임베딩 모델. 다른 모델이 로드되면 경고한다.
    embedding_model: str | None = None

    def validate(self) -> None:
        if not 0 <= self.low <= self.high <= 1:
            raise ValueError("0 ≤ low ≤ high ≤ 1이어야 합니다.")
        if not 0 <= self.margin <= 1 or self.candidates < 0:
            raise ValueError("margin은 [0, 1], candidates는 0 이상이어야 합니다.")


@dataclass(frozen=True)
class CatalogEntry:
    """Vision 임시 키(art_NN)와 RAG record_id(ArtworkRef.artwork_id). artwork_id가 없으면 해설에 쓸 수 없는 작품이다."""

    key: str
    artwork_id: str | None
    title: str | None


def config_from_dict(data: dict[str, Any]) -> DecisionConfig:
    unknown = set(data) - {f.name for f in fields(DecisionConfig)}
    if unknown:
        raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
    config = DecisionConfig(**data)
    config.validate()
    return config


def load_decision_config(path: str | Path) -> DecisionConfig:
    import yaml  # 지연 import: S1~S5 설정과 같은 방식

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return config_from_dict(data.get("decision", data))


def load_catalog(path: str | Path) -> dict[str, CatalogEntry]:
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    catalog = {}
    for key, value in (data.get("artworks") or {}).items():
        value = value or {}
        unknown = set(value) - {"artwork_id", "title"}
        if unknown:
            raise ValueError(f"{key}: 알 수 없는 카탈로그 키 {sorted(unknown)}")
        artwork_id = value.get("artwork_id")
        catalog[key] = CatalogEntry(key, str(artwork_id) if artwork_id else None, value.get("title"))
    ids = [entry.artwork_id for entry in catalog.values() if entry.artwork_id]
    if len(ids) != len(set(ids)):
        raise ValueError("카탈로그에 같은 artwork_id가 두 번 있습니다.")
    return catalog
