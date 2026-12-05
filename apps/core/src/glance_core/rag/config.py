"""
이 모듈은 .env를 직접 읽거나 SDK를 생성하지 않습니다. 공급자별 키를 분리해
Voice 설정과 충돌하지 않게 하고, 비밀값은 dataclass repr에 노출하지 않아야 합니다.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping


class RetrievalPolicy(str, Enum):
    """
    검색 실행 정책입니다. 실제 검색 방식(Dense/BM25/Hybrid)과 구분합니다.
    - ALWAYS: 유효한 작품 문맥에서 검색을 수행하는 기준 경로
    - CONDITIONAL: 공통 판단자 Jev의 검색 필요 여부를 사용
    """

    ALWAYS = "always"
    CONDITIONAL = "conditional"


class RewriteMode(str, Enum):
    """
    검색으로 진입한 질문의 재작성 정책
    """

    OFF = "off"
    ALWAYS = "always"
    CONDITIONAL = "conditional"


class RetrievalMode(str, Enum):
    """
    Retrieval 방식 선택
    - HYBRID는 Dense와 BM25의 결과를 RRF로 합친다.
    """

    DENSE = "dense"
    BM25 = "bm25"
    HYBRID = "hybrid"


class SearchScope(str, Enum):
    """
    검색할 청크의 범위. 전체 KB는 설정한 Qdrant 컬렉션 안으로 한정합니다.
    """

    ROOM = "room"
    CORPUS = "corpus"


class RagConfigurationError(ValueError):
    """
    설정이나 필요한 어댑터가 누락되어 선택한 경로를 실행할 수 없음
    """


@dataclass(frozen=True)
class RagSettings:
    """
    외부 호출 없이 생성 가능한 설정. 기본값은 조건부 검색·재작성과 전시실 Hybrid 검색입니다.

    후보 수는 검색/재정렬 예산이고 final_k는 LLM에 넘길 근거 수입니다.
    min_decision_confidence는 conditional 판단의 생략을 허용할 최소 confidence입니다.
    검색·재작성에 각각 적용하며, 정답 확률이 아니므로 실험을 통해 조정합니다.
    """

    retrieval_policy: RetrievalPolicy = RetrievalPolicy.CONDITIONAL
    rewrite_mode: RewriteMode = RewriteMode.CONDITIONAL
    retrieval_mode: RetrievalMode = RetrievalMode.HYBRID
    search_scope: SearchScope = SearchScope.ROOM
    rerank_enabled: bool = True
    dense_candidates: int = 20
    bm25_candidates: int = 20
    bm25_field: str = "bm25_text"
    bm25_k1: float = 1.2
    bm25_b: float = 0.75
    rerank_candidates: int = 20
    final_k: int = 10
    rrf_k: int = 2  # Qdrant와 같이 0부터 시작하는 순위에 더한다.
    timeout_seconds: float = 30.0
    min_decision_confidence: float = 0.7
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "glance_text_hybrid_v1"
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    llm_model: str = "gpt-6-luna"
    rewrite_model: str = "gpt-6-luna"
    decision_model: str = "jev-1.14.0"
    reranker_model: str = "rerank-v5.0-fast" # 미정
    embedding_api_key: str = field(default="", repr=False)
    llm_api_key: str = field(default="", repr=False)
    decision_api_key: str = field(default="", repr=False)
    reranker_api_key: str = field(default="", repr=False)
    qdrant_api_key: str = field(default="", repr=False)
    generation_service_tier: str = ""
    rewrite_service_tier: str = "fast"
    generation_prompt_cache: bool | None = None
    generation_prewarm: bool = False

    @property
    def cache_answers(self) -> bool:
        if self.generation_prompt_cache is not None:
            return self.generation_prompt_cache
        return self.llm_model == "gpt-6-luna" or self.llm_model.startswith("gpt-6-luna-")

    def __post_init__(self) -> None:
        """
        코드에서 직접 생성할 때도 환경변수와 동일하게 검증합니다.
        """
        for name, enum_type in (
            ("retrieval_policy", RetrievalPolicy),
            ("rewrite_mode", RewriteMode),
            ("retrieval_mode", RetrievalMode),
            ("search_scope", SearchScope),
        ):
            try:
                object.__setattr__(self, name, enum_type(getattr(self, name)))
            except ValueError as error:
                raise RagConfigurationError(f"{name}: 지원하지 않는 선택값") from error
        if not isinstance(self.rerank_enabled, bool):
            raise RagConfigurationError("rerank_enabled는 boolean이어야 합니다")
        if self.generation_prompt_cache is not None and type(self.generation_prompt_cache) is not bool:
            raise RagConfigurationError("generation_prompt_cache는 boolean이어야 합니다")
        if type(self.generation_prewarm) is not bool or (self.generation_prewarm and not self.cache_answers):
            raise RagConfigurationError("예열은 답변 프롬프트 캐싱을 사용하는 경우에만 켤 수 있습니다")
        
        for name, tier in (("RAG_GENERATION_SERVICE_TIER", self.generation_service_tier),
                           ("RAG_REWRITE_SERVICE_TIER", self.rewrite_service_tier)):
            if tier not in ("", "default", "fast"):
                raise RagConfigurationError(f"{name}는 빈 값, default, fast 중 하나여야 합니다")
        
        for name in ("dense_candidates", "bm25_candidates", "rerank_candidates", "final_k", "rrf_k", "embedding_dimensions"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise RagConfigurationError(f"{name}는 양의 정수여야 합니다")
            
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise RagConfigurationError("timeout_seconds는 유한한 양수여야 합니다")
        
        if not math.isfinite(self.min_decision_confidence) or not 0 <= self.min_decision_confidence <= 1:
            raise RagConfigurationError("min_decision_confidence는 0~1이어야 합니다")
        
        for name, upper in (("bm25_k1", None), ("bm25_b", 1)):
            value = getattr(self, name)
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or value < 0 or (upper is not None and value > upper)):
                raise RagConfigurationError(f"{name}는 유한한 0 이상의 값" + ("(1 이하)" if upper else "") + "이어야 합니다")
        
        for name in ("qdrant_url", "qdrant_collection", "embedding_model", "llm_model", "rewrite_model", "decision_model", "bm25_field"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise RagConfigurationError(f"{name}는 비어 있을 수 없습니다")
        
        if self.rerank_enabled and not self.reranker_model.strip():
            raise RagConfigurationError("reranking 활성화에는 RAG_RERANKER_MODEL이 필요합니다")
        
        active_limits = []
        if self.retrieval_mode in (RetrievalMode.DENSE, RetrievalMode.HYBRID):
            active_limits.append(self.dense_candidates)

        if self.retrieval_mode in (RetrievalMode.BM25, RetrievalMode.HYBRID):
            active_limits.append(self.bm25_candidates)

        if self.final_k > max(active_limits):
            raise RagConfigurationError("final_k는 검색 후보 수보다 클 수 없습니다")
        
        if self.rerank_enabled and self.rerank_candidates < self.final_k:
            raise RagConfigurationError("rerank_candidates는 final_k 이상이어야 합니다")

    @property
    def requires_decision(self) -> bool:
        """
        조건부 정책이 하나라도 있을 때만 공통 Jev 판단 어댑터가 필요합니다.
        """
        return self.retrieval_policy == RetrievalPolicy.CONDITIONAL or self.rewrite_mode == RewriteMode.CONDITIONAL

    @classmethod
    def from_answer_env(cls) -> RagSettings:
        """
        답변 서비스는 턴마다 재정렬을 선택하므로 독립 검색용 환경 플래그를 제외합니다.
        """
        return cls.from_env({**os.environ, "RAG_RERANK_ENABLED": "false"})

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> RagSettings:
        """
        RAG_* 변수만 읽습니다. 폐기된 설정은 잘못된 정책으로 조용히 실행하지 않고 거절합니다.
        RAG_ROUTING_MODE는 RAG_RETRIEVAL_POLICY로 바꾸고 RAG_REWRITE_DECIDER는 제거해야 합니다.
        """
        env = os.environ if environ is None else environ
        obsolete = [key for key in ("RAG_ROUTING_MODE", "RAG_REWRITE_DECIDER") if key in env]
        if obsolete:
            # 값은 오류에 담지 않습니다. 예전 rules 설정을 Jev로 임의 변환하지 않습니다.
            raise RagConfigurationError(
                f"폐기된 설정: {', '.join(obsolete)}. RAG_ROUTING_MODE 대신 "
                "RAG_RETRIEVAL_POLICY=always 또는 conditional을 사용하고 "
                "RAG_REWRITE_DECIDER를 제거하세요."
            )
        values: dict = {}
        string_fields = {
            "retrieval_policy": "RAG_RETRIEVAL_POLICY",
            "rewrite_mode": "RAG_REWRITE_MODE",
            "retrieval_mode": "RAG_RETRIEVAL_MODE",
            "search_scope": "RAG_SEARCH_SCOPE",
            "bm25_field": "RAG_BM25_FIELD",
            "qdrant_url": "RAG_QDRANT_URL",
            "qdrant_collection": "RAG_QDRANT_COLLECTION",
            "embedding_model": "RAG_EMBEDDING_MODEL",
            "llm_model": "RAG_LLM_MODEL",
            "generation_service_tier": "RAG_GENERATION_SERVICE_TIER",
            "rewrite_model": "RAG_REWRITE_MODEL",
            "rewrite_service_tier": "RAG_REWRITE_SERVICE_TIER",
            "decision_model": "RAG_DECISION_MODEL",
            "reranker_model": "RAG_RERANKER_MODEL",
            "embedding_api_key": "RAG_EMBEDDING_API_KEY",
            "llm_api_key": "RAG_LLM_API_KEY",
            "decision_api_key": "RAG_DECISION_API_KEY",
            "reranker_api_key": "RAG_RERANKER_API_KEY",
            "qdrant_api_key": "RAG_QDRANT_API_KEY",
        }
        for name, key in string_fields.items():
            if key in env:
                values[name] = env[key].strip()

        for name in ("dense_candidates", "bm25_candidates", "rerank_candidates", "final_k", "rrf_k", "embedding_dimensions", "timeout_seconds", "min_decision_confidence", "bm25_k1", "bm25_b"):
            key = "RAG_" + name.upper()
            if key in env:
                try:
                    values[name] = (float if name in ("timeout_seconds", "min_decision_confidence", "bm25_k1", "bm25_b") else int)(env[key])
                except ValueError as error:
                    raise RagConfigurationError(f"{key}: 숫자 형식 오류") from error
                
        for name in ("rerank_enabled", "generation_prompt_cache", "generation_prewarm"):
            key = "RAG_" + name.upper()
            if key not in env:
                continue
            value = env[key].strip().lower()
            if value not in ("true", "false"):
                raise RagConfigurationError(f"{key}는 true 또는 false여야 합니다")
            values[name] = value == "true"
            
        return cls(**values)
