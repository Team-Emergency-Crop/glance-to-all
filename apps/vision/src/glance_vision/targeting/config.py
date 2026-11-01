"""S3 타깃 선택·크롭 설정. 모든 값은 초기값이며 val 프레임 평가(tools/s3_eval.py)로 정한다."""

from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TargetingConfig:
    # 중심성 = exp(-d² / 2σ²). d는 박스 중심과 화면 중심의 거리(가로는 화면 너비, 세로는 높이로 나눈 값).
    center_sigma: float = 0.15
    # 크기 가중치 = min(1, 박스 면적 / 화면 면적 / size_full). 이보다 작은 박스는 비례해 감점한다.
    size_full: float = 0.02
    # 점수 = conf × 중심성 × 크기 가중치. 가장 높은 박스의 점수가 이 값 미만이면 타깃 없음(NO_ARTWORK 후보).
    min_score: float = 0.1
    # 크롭: 박스 긴 변에 양쪽 margin 비율을 더한 정사각형. 화면 밖은 pad_value 회색으로 채운다.
    crop_margin: float = 0.12
    pad_value: int = 114

    def validate(self) -> None:
        if self.center_sigma <= 0 or self.size_full <= 0:
            raise ValueError("center_sigma와 size_full은 0보다 커야 합니다.")
        if not 0 <= self.min_score < 1 or not 0 <= self.crop_margin <= 1 or not 0 <= self.pad_value <= 255:
            raise ValueError("min_score는 [0,1), crop_margin은 [0,1], pad_value는 0~255여야 합니다.")


def config_from_dict(data: dict[str, Any]) -> TargetingConfig:
    unknown = set(data) - {f.name for f in fields(TargetingConfig)}
    if unknown:
        raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
    config = TargetingConfig(**data)
    config.validate()
    return config


def load_targeting_config(path: str | Path | None = None) -> TargetingConfig:
    """path가 없으면 기본값."""
    if path is None:
        return TargetingConfig()
    import yaml  # 지연 import: S1·S2 설정과 같은 방식

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return config_from_dict(data.get("targeting", data))
