"""
Core 입력을 내부 불변 자료형으로 복사하고 검색 근거를 표현합니다.

음성·출처 이벤트는 Core의 기존 클래스를 그대로 재사용한다.
모양이 같은 별도 클래스를 만들면 Core text_deltas()의 isinstance 검사를 통과하지 못합니다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from glance.v1 import common_pb2
from glance_core.orchestration.rag_port import (
    InsufficientEvidence, RagEvent as CoreRagEvent, SourcesFound, TextDelta,
)

from .config import SearchScope


@dataclass(frozen=True)
class DisplaySummary:
    """
    화면 출력을 요청한 RAG 호출에만 전달하는 작품명과 완성 문구.
    """

    title: str | None
    summary: str


@dataclass(frozen=True)
class ArtworkIdentificationRequired:
    """
    검색에 필요한 작품이 미확정인 턴의 마지막 이벤트.
    안내 문구는 Core에서 사용하는 문구를 사용하면 될 것 같습니다.
    """


RagEvent = CoreRagEvent | ArtworkIdentificationRequired | DisplaySummary


class RagAdapterError(RuntimeError):
    """
    공급자 응답/계약 오류. 근거 부족이라는 정상 결과와 구분합니다.
    """


class RetrievalStatus(str, Enum):
    """
    Generator에 전달할 실제 검색 상태. 질문의 의도 분류와 구분합니다.
    """

    NOT_REQUESTED = "not_requested"  # 대화/history만 사용하도록 검색을 생략함
    FOUND = "found"                  # 검색 근거가 있으며 출처를 전달할 수 있음
    EMPTY = "empty"                  # 검색은 완료했지만 근거를 찾지 못함
    UNAVAILABLE = "unavailable"      # 확정 작품 또는 KB 매핑이 없어 검색하지 못함


@dataclass(frozen=True)
class DialogueMessage:
    """
    이전 대화 한 건. 텍스트는 Knowledge Base 근거가 아닌 대화 참고 정보입니다.
    """

    role: str
    text: str


@dataclass(frozen=True)
class RagRequest:
    """
    Core가 넘긴 작업 시작 시점의 문맥. 현재 질문은 history와 별도입니다.
    """
    session_id: str
    request_id: str
    turn_id: str
    artwork_context_version: int
    artwork_id: str
    artwork_title: str
    artist_id: str
    language: str
    question: str
    recent_dialogue: tuple[DialogueMessage, ...]
    include_display_summary: bool = False

    @classmethod
    def from_core(cls, context: common_pb2.TurnContext, question: str) -> RagRequest:
        """
        가변 protobuf의 값만 복사합니다. caller의 문맥을 수정하거나 보관하지 않습니다.
        """
        if not isinstance(context, common_pb2.TurnContext):
            raise TypeError("context는 common_pb2.TurnContext여야 합니다")
        
        if not isinstance(question, str):
            raise TypeError("question은 문자열이어야 합니다")

        roles = {common_pb2.DIALOGUE_ROLE_USER: "user", common_pb2.DIALOGUE_ROLE_ASSISTANT: "assistant"}
        history = tuple(
            DialogueMessage(roles[m.role], m.text)
            for m in context.recent_dialogue if m.role in roles and m.text.strip()
        )

        return cls(
            session_id=context.ref.metadata.session_id,
            request_id=context.ref.metadata.request_id,
            turn_id=context.ref.turn_id,
            artwork_context_version=context.ref.artwork_context_version,
            artwork_id=context.artwork.artwork_id.strip(),
            artwork_title=context.artwork.title,
            artist_id=context.artwork.artist_id,
            language=context.language or "ko-KR",
            question=question.strip(),
            recent_dialogue=history,
        )


@dataclass(frozen=True)
class Decision:
    """
    검색 필요 여부와, 검색한다면 질의 보완이 필요한지의 독립 판단입니다.

    두 값은 원래 판단 결과를 보존합니다. 최종 옵션을 적용한 서비스가 검색을
    생략할 때 재작성도 생략합니다. 각 confidence는 해당 판단의 생략 허용 여부에
    독립적으로 사용하며, 정답 확률이 아닙니다.
    """

    needs_retrieval: bool = True
    needs_rewrite: bool = False
    retrieval_confidence: float = 1.0
    rewrite_confidence: float = 1.0

    def __post_init__(self) -> None:
        """
        공급자가 반환한 boolean과 confidence 범위를 검사합니다.
        """
        if not isinstance(self.needs_retrieval, bool):
            raise RagAdapterError("needs_retrieval은 boolean이어야 합니다")
        
        if not isinstance(self.needs_rewrite, bool):
            raise RagAdapterError("needs_rewrite는 boolean이어야 합니다")

        for name in ("retrieval_confidence", "rewrite_confidence"):
            confidence = getattr(self, name)
            if (isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                    or not 0 <= confidence <= 1):
                raise RagAdapterError(f"decision {name}는 유한한 0~1이어야 합니다")


@dataclass(frozen=True)
class ExhibitionRoom:
    """
    전시실 이름이 다른 전시관과 겹쳐도 구분할 수 있는 위치입니다.
    """
    gallery: str
    room: str

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in (self.gallery, self.room)):
            raise ValueError("전시관과 전시실 이름이 필요합니다")

    @classmethod
    def parse_many(cls, value: object) -> tuple[ExhibitionRoom, ...]:
        if not isinstance(value, (list, tuple)):
            raise RagAdapterError("metadata.rooms는 배열이어야 합니다")
        
        try:
            return tuple(cls(item["gallery"], item["room"]) for item in value)
        except (KeyError, TypeError, ValueError) as error:
            raise RagAdapterError("전시관·전시실 payload 형식 오류") from error


@dataclass(frozen=True)
class RetrievalScope:
    """
    현재 작품의 KB 연결과 명시적인 검색 범위입니다.
    record_ids는 현재 작품의 연결을 유지하며, 같은 방의 다른 작품 ID로 확장하지 않습니다.
    room 검색은 전시실을 확정해야 합니다. corpus 검색도 현재 작품 연결은 보존합니다.
    """
    artwork_id: str
    record_ids: tuple[str, ...]
    room: ExhibitionRoom | None = None
    search_scope: SearchScope = SearchScope.ROOM

    def __post_init__(self) -> None:
        """
        전시품 ID의 빈 목록이나 중복을 허용하지 않습니다.
        """
        if not isinstance(self.record_ids, (tuple, list)):
            raise ValueError("record_ids는 배열이어야 합니다")

        object.__setattr__(self, "record_ids", tuple(self.record_ids))
        if not isinstance(self.artwork_id, str) or not self.artwork_id.strip() or not self.record_ids or any(not isinstance(x, str) or not x.strip() for x in self.record_ids):
            raise ValueError("검색 범위에는 작품 ID와 비어 있지 않은 record_ids가 필요합니다")

        if len(set(self.record_ids)) != len(self.record_ids):
            raise ValueError("record_ids가 중복되었습니다")
        
        if self.room is not None and not isinstance(self.room, ExhibitionRoom):
            raise ValueError("room은 ExhibitionRoom이어야 합니다")
        
        try:
            object.__setattr__(self, "search_scope", SearchScope(self.search_scope))
        except (ValueError, TypeError) as error:
            raise ValueError("search_scope는 room 또는 corpus여야 합니다") from error

    def accepts(self, evidence: Evidence) -> bool:
        """
        전체 KB는 위치 제한 없이, 전시실 모드는 위치 또는 초기 작품 연결을 검증합니다.
        """
        if self.search_scope == SearchScope.CORPUS:
            return True
        
        if self.room is not None:
            return self.room in evidence.rooms
        
        return bool(set(self.record_ids).intersection(evidence.record_ids))


@dataclass(frozen=True)
class AdditionalEvidenceScope(RetrievalScope):
    """
    고정 설명을 제외한 추가 검색에만 사용합니다.
    """
    excluded_chunk_ids: tuple[str, ...] = ()

    def accepts(self, evidence: Evidence) -> bool:
        return evidence.chunk_id not in self.excluded_chunk_ids and super().accepts(evidence)


@dataclass(frozen=True)
class Evidence:
    """
    청크 본문과 원출처. score의 척도는 검색기마다 달라 공통 threshold로 쓰지 않습니다.
    """

    chunk_id: str
    parent_doc_id: str
    text: str
    title: str
    doc_type: str
    source: str
    source_url: str | None
    record_ids: tuple[str, ...]
    score: float | None = None
    rooms: tuple[ExhibitionRoom, ...] = ()

    def __post_init__(self) -> None:
        """
        깨진 payload를 정상 검색 결과처럼 LLM에 전달하지 않습니다.
        """
        if not isinstance(self.record_ids, (tuple, list)):
            raise RagAdapterError("근거의 record_ids는 배열이어야 합니다")

        object.__setattr__(self, "record_ids", tuple(self.record_ids))
        if not isinstance(self.rooms, (tuple, list)) or any(not isinstance(room, ExhibitionRoom) for room in self.rooms):
            raise RagAdapterError("근거의 rooms는 ExhibitionRoom 배열이어야 합니다")
        
        object.__setattr__(self, "rooms", tuple(self.rooms))
        for name in ("chunk_id", "parent_doc_id", "text", "title", "source"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise RagAdapterError(f"근거의 {name}가 비어 있습니다")

        if self.doc_type not in ("exhibit", "background"):
            raise RagAdapterError("근거의 doc_type이 올바르지 않습니다")
        
        if self.source_url is not None and not isinstance(self.source_url, str):
            raise RagAdapterError("source_url은 문자열 또는 None이어야 합니다")
        
        if not self.record_ids or any(not isinstance(x, str) or not x.strip() for x in self.record_ids):
            raise RagAdapterError("근거에 record_ids가 없습니다")
        
        if self.score is not None and (isinstance(self.score, bool) or not isinstance(self.score, (int, float)) or not math.isfinite(self.score)):
            raise RagAdapterError("근거 점수는 유한한 숫자여야 합니다")

    @classmethod
    def from_payload(cls, payload: Mapping, score: float | None = None) -> Evidence:
        """
        knowledge-index의 Qdrant payload를 읽으며 URL 누락은 그대로 보존합니다.
        """
        try:
            meta = payload["metadata"]
            records = meta["record_ids"]
            if not isinstance(records, (list, tuple)):
                raise TypeError("record_ids는 배열이어야 합니다")

            return cls(
                chunk_id=payload["chunk_id"],
                parent_doc_id=payload["parent_doc_id"],
                text=payload["text"],
                title=payload["title"],
                doc_type=payload["doc_type"],
                source=meta["source"],
                source_url=meta.get("source_url"),
                record_ids=tuple(records),
                score=score,
                rooms=ExhibitionRoom.parse_many(meta.get("rooms", [])),
            )

        except (KeyError, TypeError) as error:
            raise RagAdapterError("Qdrant 근거 payload 형식 오류") from error

    def source_label(self) -> str:
        """
        기존 SourcesFound(list[str]) 계약에 맞춰 출처와 근거 식별자를 보존합니다.
        """
        location = f" · {self.source_url}" if self.source_url else ""

        return f"{self.source} · {self.title}{location} [{self.parent_doc_id}; {self.chunk_id}]"


@dataclass(frozen=True)
class RetrievalResult:
    """
    공통 생성 입력에 넣을 검색 결과. 빈 근거의 원인도 명시적으로 보존합니다.

    서버 오류/timeout은 이 자료형으로 숨기지 않고 예외로 전파합니다.
    이 상태는 RAG 내부 자료형이며 Core의 이벤트 계약을 변경하지 않습니다.
    """

    status: RetrievalStatus
    evidence: tuple[Evidence, ...] = ()
    reason: str | None = None
    scope: RetrievalScope | None = None
    pinned_evidence: tuple[Evidence, ...] = ()

    @property
    def generation_evidence(self) -> tuple[Evidence, ...]:
        return self.pinned_evidence + self.evidence

    def __post_init__(self) -> None:
        """
        검색 상태와 근거의 모순을 생성 모델 호출 전에 거절합니다.
        """
        if self.scope is not None and not isinstance(self.scope, RetrievalScope):
            raise RagAdapterError("검색 결과의 scope 형식이 올바르지 않습니다")
        try:
            object.__setattr__(self, "status", RetrievalStatus(self.status))
        except (ValueError, TypeError) as error:
            raise RagAdapterError("지원하지 않는 검색 상태입니다") from error
        
        if not isinstance(self.evidence, (tuple, list)) or any(not isinstance(item, Evidence) for item in self.evidence):
            raise RagAdapterError("검색 결과에는 Evidence 배열이 필요합니다")
        
        object.__setattr__(self, "evidence", tuple(self.evidence))
        if not isinstance(self.pinned_evidence, tuple) or any(not isinstance(item, Evidence) for item in self.pinned_evidence):
            raise RagAdapterError("고정 설명에는 Evidence 튜플이 필요합니다")
        
        if (self.status == RetrievalStatus.FOUND) != bool(self.generation_evidence):
            raise RagAdapterError("FOUND 상태에만 비어 있지 않은 검색 근거가 있어야 합니다")
        
        if self.status == RetrievalStatus.UNAVAILABLE:
            if not isinstance(self.reason, str) or not self.reason.strip():
                raise RagAdapterError("검색 불가 상태에는 사유가 필요합니다")
        
        elif self.reason is not None:
            raise RagAdapterError("검색 불가 사유는 UNAVAILABLE 상태에서만 사용합니다")
