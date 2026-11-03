"""Core가 주입할 RAG 서비스·설정·기존 이벤트 계약을 공개한다.

import만으로 환경변수를 읽거나 외부 클라이언트를 생성하지 않는다.
main.py의 FakeRag 교체는 후속 통합 작업이다.
"""

from .config import RagConfigurationError, RagSettings
from .schemas import InsufficientEvidence, RagEvent, SourcesFound, TextDelta
from .service import RagService
from .runtime import open_rag

__all__ = [
    "RagService", "RagSettings", "RagConfigurationError", "RagEvent",
    "TextDelta", "SourcesFound", "InsufficientEvidence", "open_rag",
]
