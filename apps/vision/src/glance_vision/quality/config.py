"""S1 설정. 모든 값은 초기값이며 실험(capture-lab, 현장 프레임)으로 조정한다.

코드에 값을 박지 않고 config/s1_quality.yaml(또는 dict)로 덮어쓴다. 알 수 없는 키는 오타를 막기 위해 오류로 처리한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from glance_vision.quality.motion import MotionGateOptions


@dataclass(frozen=True)
class QualityConfig:
    # 자이로 게이트 (입력: rad/s). 웹 실험실과 같은 초기값.
    gyro: MotionGateOptions = field(default_factory=lambda: MotionGateOptions(0.05, 300.0, 200.0))
    # 영상 백업 게이트 (입력: ROI 너비/초). 프레임 5Hz 안팎 기준. S21 실측에서 자이로 0.05 rad/s ≈ 0.025~0.03 ROI/s라
    # 임계값을 0.03으로, 반응 지연을 줄이려 창을 400ms로 잡았다(초기값, 추가 측정으로 조정).
    image: MotionGateOptions = field(default_factory=lambda: MotionGateOptions(0.03, 400.0, 400.0))
    # 자이로 샘플이 이 시간(ms) 넘게 끊기면 자이로를 믿지 않고 영상 백업으로 판정한다.
    gyro_stale_ms: float = 500.0
    # 지표를 계산할 중앙 영역 비율과, 계산 전 축소 너비(선명도 절대값은 이 설정에서만 비교 가능).
    roi_fraction: float = 0.5
    metrics_max_width: int = 160
    saturation_luma: float = 250.0
    # 영상 이동량 신뢰도(response)가 이 값 미만이면 영상 판정을 믿지 않고 MOVING으로 본다(질감 없음).
    image_min_response: float = 0.05
    # 눈부심 감점 구간(S4 점수에서 사용).
    glare_start: float = 0.02
    glare_end: float = 0.25


def _build(cls: type, data: dict[str, Any]):
    names = {f.name for f in fields(cls)}
    unknown = set(data) - names
    if unknown:
        raise ValueError(f"알 수 없는 설정 키: {sorted(unknown)}")
    return data


def config_from_dict(data: dict[str, Any], base: QualityConfig | None = None) -> QualityConfig:
    config = base or QualityConfig()
    data = dict(data)
    for key in ("gyro", "image"):
        if key in data:
            sub = _build(MotionGateOptions, dict(data.pop(key)))
            current: MotionGateOptions = getattr(config, key)
            config = replace(config, **{key: replace(current, **sub)})
    _build(QualityConfig, data)
    config = replace(config, **data)
    config.gyro.validate()
    config.image.validate()
    if not (0 < config.roi_fraction <= 1) or config.metrics_max_width < 3:
        raise ValueError("roi_fraction은 (0,1], metrics_max_width는 3 이상이어야 합니다.")
    return config


def load_quality_config(path: str | Path | None = None) -> QualityConfig:
    """path가 없으면 기본값. YAML 읽기에는 pyyaml이 필요하다."""
    if path is None:
        return QualityConfig()
    import yaml  # 지연 import: 기본값만 쓸 때는 필요 없다.

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return config_from_dict(data.get("quality", data))
