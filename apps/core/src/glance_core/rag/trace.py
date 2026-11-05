"""선택적인 실행 관찰 경계. 관찰자는 실행별로 주입하며 전역 기록을 보관하지 않습니다."""

import asyncio
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict

from .schemas import Evidence

TraceObserver = Callable[[str, dict], None]


def observe(observer: TraceObserver | None, kind: str, **data) -> None:
    """
    기록 소비자의 변경이 실제 검색·생성 입력에 영향을 주지 않도록 사본을 전달합니다.
    """
    if observer is not None:
        observer(kind, deepcopy(data))


@contextmanager
def observe_stage(observer: TraceObserver | None, stage: str) -> Iterator[None]:
    """
    검색·답변 생성의 경과 시간을 관찰합니다. 실패·취소는 원래 예외로 전달합니다.
    """
    if observer is None:
        yield
        return
    started = time.monotonic()
    observe(observer, "stage_started", stage=stage)

    def finish(status: str) -> None:
        observe(observer, "stage_finished", stage=stage, status=status,
                duration_ms=round((time.monotonic() - started) * 1000, 1))

    try:
        yield
    except BaseException as error:
        # 관찰 큐가 가득 차도 원래 오류나 취소를 덮어쓰지 않습니다.
        try:
            finish("cancelled" if isinstance(error, (asyncio.CancelledError, GeneratorExit)) else "error")
        except Exception:
            pass
        raise
    else:
        finish("completed")


def evidence_data(evidence: Sequence[Evidence]) -> list[dict]:
    """
    점수·출처·연결 ID를 포함하며 벡터나 인증 정보는 넣지 않습니다.
    """
    return [asdict(item) for item in evidence]
