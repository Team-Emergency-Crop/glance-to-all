"""S6 판정: S5 검색 결과를 RECOGNIZED·UNCERTAIN·UNKNOWN·NO_ARTWORK로 정하고 작품 카탈로그 ID를 붙인다."""

from glance_vision.decision.config import (
    CatalogEntry,
    DecisionConfig,
    load_catalog,
    load_decision_config,
)
from glance_vision.decision.rules import NO_ARTWORK, RECOGNIZED, UNCERTAIN, UNKNOWN, Decision, decide

__all__ = [
    "NO_ARTWORK",
    "RECOGNIZED",
    "UNCERTAIN",
    "UNKNOWN",
    "CatalogEntry",
    "Decision",
    "DecisionConfig",
    "decide",
    "load_catalog",
    "load_decision_config",
]
