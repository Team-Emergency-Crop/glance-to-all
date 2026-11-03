"""선택적인 실행 관찰 경계. 관찰자는 실행별로 주입하며 전역 기록을 보관하지 않습니다."""

from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import asdict

from .schemas import Evidence

TraceObserver = Callable[[str, dict], None]


def observe(observer: TraceObserver | None, kind: str, **data) -> None:
    """기록 소비자의 변경이 실제 검색·생성 입력에 영향을 주지 않도록 사본을 전달합니다."""
    if observer is not None:
        observer(kind, deepcopy(data))


def evidence_data(evidence: Sequence[Evidence]) -> list[dict]:
    """점수·출처·연결 ID를 포함하며 벡터나 인증 정보는 넣지 않습니다."""
    return [asdict(item) for item in evidence]
