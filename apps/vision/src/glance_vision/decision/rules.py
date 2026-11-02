"""S6 판정: S3 타깃 유무와 S5 검색 결과(작품별 최고 유사도)로 RecognitionOutcome을 정한다.

    타깃 없음(matches None)                       → NO_ARTWORK
    1위 < low                                     → UNKNOWN (목록 밖 전시품)
    1위 ≥ high 그리고 1위 − 2위 ≥ margin          → RECOGNIZED, 단 카탈로그 ID가 없으면 UNKNOWN
    그 외                                         → UNCERTAIN
candidates에는 카탈로그 ID가 있는 작품만 유사도 순으로 넣는다. 유사도는 보정된 확률이 아니다.
"""

from __future__ import annotations

from dataclasses import dataclass

from glance_vision.decision.config import CatalogEntry, DecisionConfig
from glance_vision.embedding import Match

RECOGNIZED, UNCERTAIN, UNKNOWN, NO_ARTWORK = "RECOGNIZED", "UNCERTAIN", "UNKNOWN", "NO_ARTWORK"


@dataclass(frozen=True)
class Decision:
    outcome: str
    # 판정 이유(로그·확인용): no_target, low_score, recognized, no_catalog_id, low_margin, mid_score
    reason: str
    top: Match | None
    margin: float | None
    # RECOGNIZED일 때만 설정한다.
    selected: CatalogEntry | None
    candidates: list[tuple[CatalogEntry, float]]

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome, "reason": self.reason,
            "top": None if self.top is None else self.top.as_dict(),
            "margin": None if self.margin is None else round(self.margin, 4),
            "selected": None if self.selected is None else
            {"artwork_key": self.selected.key, "artwork_id": self.selected.artwork_id, "title": self.selected.title},
            "candidates": [{"artwork_key": e.key, "artwork_id": e.artwork_id, "score": round(s, 4)}
                           for e, s in self.candidates],
        }


def decide(matches: list[Match] | None, catalog: dict[str, CatalogEntry], config: DecisionConfig) -> Decision:
    if not matches:
        return Decision(NO_ARTWORK, "no_target", None, None, None, [])
    top = matches[0]
    margin = top.score - matches[1].score if len(matches) > 1 else top.score
    candidates = [(catalog[m.artwork_key], m.score) for m in matches
                  if m.artwork_key in catalog and catalog[m.artwork_key].artwork_id][: config.candidates]
    entry = catalog.get(top.artwork_key)
    if top.score < config.low:
        return Decision(UNKNOWN, "low_score", top, margin, None, candidates)
    if top.score >= config.high and margin >= config.margin:
        if entry is None or not entry.artwork_id:
            return Decision(UNKNOWN, "no_catalog_id", top, margin, None, candidates)
        return Decision(RECOGNIZED, "recognized", top, margin, entry, candidates)
    return Decision(UNCERTAIN, "low_margin" if top.score >= config.high else "mid_score", top, margin, None, candidates)
