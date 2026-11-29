"""
근거 기반 프롬프트와 질의 재작성 프롬프트를 공급자 TextModel에 전달합니다.

실제 Luna/OpenAI 호출은 adapters.py의 TextModel 구현을 주입합니다.
이 모듈은 Core의 현재 질문과 Knowledge Base 근거를 구분해 입력으로 구성합니다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import asdict

from .interfaces import TextModel
from .prompt import ANSWER_INSTRUCTIONS, DISPLAY_SENTENCE_INSTRUCTIONS, REWRITE_INSTRUCTIONS
from .schemas import RagAdapterError, RagRequest, RetrievalResult
from .trace import TraceObserver, observe


def request_data(request: RagRequest) -> dict:
    """
    공급자에 필요한 질문 문맥만 직렬화합니다.
    내부 세션 ID나 키는 포함하지 않습니다.
    """
    return {
        "question": request.question,
        "language": request.language,
        "artwork": {
            "id": request.artwork_id,
            "title": request.artwork_title,
            "artist_id": request.artist_id
        },
        "recent_dialogue": [{
            "role": message.role,
            "text": message.text
        } for message in request.recent_dialogue],
    }


async def close_stream(stream: AsyncIterator) -> None:
    """
    지원하는 iterator만 닫습니다. 취소된 공급자 스트림의 연결 정리에 사용합니다.
    """
    close = getattr(stream, "aclose", None)
    if close is not None:
        await close()


class PromptAnswerGenerator:
    """
    검색 여부와 무관하게 TextModel을 공통 AnswerGenerator 계약으로 감싸는 어댑터
    """

    def __init__(
            self,
            model: TextModel,
            *,
            answer_instructions: str = ANSWER_INSTRUCTIONS,
            observer: TraceObserver | None = None
        ) -> None:
        """
        공유 클라이언트의 수명은 호출자에게 남겨 둡니다.
        """
        self.model = model
        self.answer_instructions = answer_instructions
        self.observer = observer

    async def stream(
        self,
        request: RagRequest,
        retrieval: RetrievalResult,
    ) -> AsyncIterator[str]:
        """
        원래 질문·전체 history·검색 상태·근거를 조립해 새 delta만 전달합니다.
        검색 생략과 검색 결과 없음을 구분하고, 이전 답변을 별도로 추출하지 않습니다.
        """
        data = request_data(request)
        if not isinstance(retrieval, RetrievalResult):
            raise RagAdapterError("생성기에는 RetrievalResult가 필요합니다")
        
        data["retrieval"] = {"status": retrieval.status.value, "reason": retrieval.reason}
        if retrieval.scope is not None:
            data["retrieval"]["scope"] = asdict(retrieval.scope)

        data["evidence"] = [{
            "chunk_id": item.chunk_id,
            "parent_doc_id": item.parent_doc_id,
            "title": item.title,
            "doc_type": item.doc_type,
            "text": item.text,
            "source": item.source,
            "source_url": item.source_url,
            "record_ids": list(item.record_ids),
            "rooms": [asdict(room) for room in item.rooms],
            "linked_to_current_artwork": (bool(set(retrieval.scope.record_ids).intersection(item.record_ids)) 
                                          if retrieval.scope is not None else None
            )} for item in retrieval.generation_evidence
        ]
        if retrieval.pinned_evidence:
            for index, item in enumerate(data["evidence"]):
                item["origin"] = "pinned_description" if index < len(retrieval.pinned_evidence) else "retrieval"

        input_text = json.dumps(data, ensure_ascii=False)
        instructions = self.answer_instructions
        if request.include_display_summary:
            instructions += DISPLAY_SENTENCE_INSTRUCTIONS
        observe(
            self.observer,
            "prompt", purpose="answer",
            instructions=instructions,
            input_text=input_text
        )
        stream = self.model.stream(
            instructions=instructions,
            input_text=input_text
        )

        try:
            async for delta in stream:
                if not isinstance(delta, str):
                    raise RagAdapterError("LLM delta는 문자열이어야 합니다")
                
                if delta:
                    yield delta

        finally:
            await close_stream(stream)


class PromptQueryRewriter:
    """
    같은 TextModel 경계를 사용하되 검색 질의 재작성만 수행합니다.
    """

    def __init__(
            self,
            model: TextModel,
            max_characters: int = 2000,
            *,
            observer: TraceObserver | None = None
        ) -> None:
        """
        비정상적으로 긴 재작성 응답을 제한합니다. 토큰 한도를 대신하지 않습니다.
        """
        if max_characters < 1:
            raise ValueError("max_characters는 양수여야 합니다")
        
        self.model = model
        self.max_characters = max_characters
        self.observer = observer

    async def rewrite(self, request: RagRequest) -> str:
        """
        출력을 모아 한 검색 문자열로 반환합니다. 빈 결과/오류는 호출자가 구분합니다.
        """
        input_text = json.dumps(request_data(request), ensure_ascii=False)
        observe(
            self.observer,
            "prompt",
            purpose="rewrite",
            instructions=REWRITE_INSTRUCTIONS,
            input_text=input_text
        )
        stream = self.model.stream(instructions=REWRITE_INSTRUCTIONS, input_text=input_text)
        parts: list[str] = []
        length = 0
        try:
            async for delta in stream:
                if not isinstance(delta, str):
                    raise RagAdapterError("재작성 delta는 문자열이어야 합니다")
                
                length += len(delta)
                if length > self.max_characters:
                    raise RagAdapterError("재작성 응답이 길이 제한을 초과했습니다")
                
                parts.append(delta)
        finally:
            await close_stream(stream)
        return "".join(parts).strip()
