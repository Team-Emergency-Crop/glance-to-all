"""
운영 검색 workflow를 재사용하여 원질문 또는 재작성 기반 검색을 평가합니다.

답변·초기 해설·선행 대화를 생성하지 않으며 정답 근거를 공급자 입력에 넣지 않습니다.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import quote

import httpx
from glance.v1 import common_pb2
from glance_core.orchestration.turn_context import DialogueHistory, build_turn_context

from ..adapters import QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from ..config import RagConfigurationError, RetrievalMode, SearchScope
from ..lexical import KiwiTextProcessor
from ..prompt import REWRITE_INSTRUCTIONS
from ..runtime import build_retrieval_workflow, build_retriever
from ..schemas import RagRequest, RetrievalScope
from .cases import digest
from .queries import context_digest, input_context


def public_settings(settings):
    """
    모델·검색 정책·후보 예산 등 결과 보고서에 공개할 실행 설정을 반환합니다.
    """
    # API 키나 개인 서버 주소가 섞이지 않도록 허용한 설정 이름만 명시합니다.
    names = ("retrieval_policy", "rewrite_mode", "retrieval_mode", "search_scope", "rerank_enabled",
             "dense_candidates", "bm25_candidates", "final_k", "rrf_k", "bm25_field",
             "bm25_k1", "bm25_b", "embedding_model", "embedding_dimensions",
             "rewrite_model", "decision_model", "min_decision_confidence", "timeout_seconds",
             "qdrant_collection")
    return {k: getattr(settings, k) for k in names}


class LiveBackend:
    """
    실제 재작성·검색 호출과 시작 시 검증, HTTP 클라이언트 수명을 관리합니다.
    Qdrant는 조회만 하며, 주입받은 클라이언트의 종료 책임은 호출자에게 남깁니다.
    """

    def __init__(self, settings, dataset, corpus, mode, *, client=None):
        """
        실행 설정·평가 자료와 작품 매핑을 준비하며 외부 요청은 보내지 않습니다.
        클라이언트가 없으면 진입 시 직접 만들고 종료하며, Kiwi 분석기는 여러 턴에서 공유합니다.
        """
        if mode not in ("retrieval", "dialogue"):
            raise ValueError("Unknown evaluation mode")
        self.settings, self.dataset, self.corpus, self.mode = settings, dataset, corpus, mode
        self.client = client
        self.owns_client = client is None
        self.lexical = KiwiTextProcessor()
        self.mapping = {c["artwork_id"]: (c["artwork_id"],) for c in dataset["cases"]}

    async def __aenter__(self):
        """
        선택 모드의 설정과 Qdrant 컬렉션·기준 KB를 검사한 뒤 실행 객체를 반환합니다.
        모델 API는 호출하지 않으며, 초기화 실패·취소 시 소유한 클라이언트를 정리합니다.
        """
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=self.settings.timeout_seconds, follow_redirects=False)

        try:
            if self.mode == "dialogue":
                build_retrieval_workflow(self.settings, client=self.client, artwork_to_record_ids=self.mapping,
                                  lexical_processor=self.lexical)
            else:
                build_retriever(self.settings, client=self.client, lexical_processor=self.lexical)

            async with asyncio.timeout(self.settings.timeout_seconds):
                if self.settings.retrieval_mode != RetrievalMode.BM25:
                    await QdrantDenseStore(self.settings, self.client).check_collection()

                if self.settings.retrieval_mode != RetrievalMode.DENSE:
                    await QdrantBM25Store(self.settings, self.client, lexical_processor=self.lexical).check_collection()

            await self._verify_corpus()

            return self
        
        except BaseException:
            if self.owns_client:
                await self.client.aclose()

            raise

    async def __aexit__(self, *_):
        """
        직접 만든 HTTP 클라이언트만 닫으며 실행 중 발생한 예외는 억제하지 않습니다.
        """
        if self.owns_client:
            await self.client.aclose()

    async def _verify_corpus(self):
        """
        컬렉션 전체를 순회해 청크 ID·본문·임베딩 입력 해시·메타데이터를 로컬 KB와 대조합니다.
        누락·중복·추가 청크와 진행되지 않는 페이지를 거절하며, 벡터 수치 자체는 조회하지 않습니다.
        """
        url = self.settings.qdrant_url.rstrip("/") + "/collections/" + quote(self.settings.qdrant_collection, safe="") + "/points/scroll"
        headers = {"api-key": self.settings.qdrant_api_key} if self.settings.qdrant_api_key else {}
        seen, offsets, offset = set(), set(), None

        async with asyncio.timeout(max(60, self.settings.timeout_seconds)):
            while True:
                body = {"limit": 128, "with_vector": False, "with_payload": True}

                if offset is not None:
                    body["offset"] = offset

                response = await self.client.post(url, headers=headers, json=body)
                if response.status_code != 200:
                    raise ValueError("Evaluation collection verification failed")
                
                result = response.json()["result"]
                for point in result["points"]:
                    actual = point["payload"]
                    key = actual["chunk_id"]
                    expected = self.corpus.get(key)

                    if key in seen or expected is None:
                        raise ValueError("Collection has duplicate or unexpected chunks")
                    
                    for field in ("parent_doc_id", "text", "title", "doc_type", "embedding_text_hash", "metadata"):
                        if actual.get(field) != expected.get(field):
                            raise ValueError("Collection payload differs from pinned evaluation corpus")
                        
                    seen.add(key)

                offset = result["next_page_offset"]
                if offset is None:
                    break

                marker = json.dumps(offset)
                if not result["points"] or marker in offsets or len(seen) > len(self.corpus):
                    raise ValueError("Collection scroll did not advance")
                
                offsets.add(marker)

        if seen != set(self.corpus):
            raise ValueError("Collection is missing evaluation chunks")

    def _validate_evidence(self, rows, case):
        """
        KB 정합성을 대조하고 room 모드에만 전시실 제한을 적용합니다.
        """
        for row in rows:
            expected = self.corpus.get(row["chunk_id"])
            actual_rooms = row.get("rooms")
            expected_rooms = expected.get("metadata", {}).get("rooms") if expected else None
            if (not expected or expected["parent_doc_id"] != row["parent_doc_id"]
                    or expected["text"] != row["text"]
                    or not isinstance(actual_rooms, (list, tuple))
                    or not isinstance(expected_rooms, (list, tuple))
                    or list(actual_rooms) != list(expected_rooms)):
                raise ValueError("Returned evidence differs from pinned corpus")
            if self.settings.search_scope == SearchScope.ROOM and case["room"] not in row["rooms"]:
                raise ValueError("Returned evidence is outside the selected room")

    async def execute(self, case, question, history, *, auto=False):
        """재작성·검색만 실행하고 후보·최종 근거·질의·시간을 기록합니다."""
        if auto:
            raise ValueError("Evaluation does not generate or load introductory answers")
        start = time.monotonic()
        record = {"question": question, "history": [
            {"role": "user" if m.role == common_pb2.DIALOGUE_ROLE_USER else "assistant", "text": m.text}
            for m in history.snapshot()], "events": [], "answer": None, "sources": [],
            "original_query": question, "rewritten_query": None, "retrieval_query": question,
            "candidates": [], "final_evidence": [], "retrieval_status": "not_run",
            "first_text_ms": None, "answer_generation": False, "status": "running",
            "search_scope": self.settings.search_scope.value,
            "origin": "rewrite_retrieval" if self.mode == "dialogue" else "retrieval_only"}
        
        def observer(kind, data):
            """
            관찰 이벤트를 경과 시간과 함께 보존하고 검색 후보·최종 근거·재작성 질의를 기록합니다.
            """
            if len(record["events"]) >= 1000:
                raise ValueError("Evaluation trace limit exceeded")
            
            record["events"].append({"type": kind, "data": data,
                                     "elapsed_ms": (time.monotonic() - start) * 1000})
            
            if kind == "retrieval_candidates":
                self._validate_evidence(data["candidates"], case)
                record["candidates"] = data["candidates"]
            elif kind == "retrieval":
                record["final_evidence"] = data["evidence"]
                record["retrieval_status"] = data["status"]
            elif kind == "rewrite":
                record["rewritten_query"] = data["rewritten_query"]
                record["retrieval_query"] = data["query"]
        try:
            if self.mode == "retrieval":
                async with asyncio.timeout(self.settings.timeout_seconds):
                    scope = RetrievalScope(case["artwork_id"], (case["artwork_id"],),
                                           search_scope=self.settings.search_scope)
                    if self.settings.search_scope == SearchScope.ROOM:
                        scope = await QdrantRoomScopeResolver(self.settings, self.client).resolve(scope)
                        if scope.room is None or asdict(scope.room) != case["room"]:
                            raise ValueError("Resolved room differs from scenario")
                    record["retrieval_scope"] = asdict(scope)
                    
                    retriever = build_retriever(self.settings, client=self.client, observer=observer,
                                               lexical_processor=self.lexical)
                    evidence = await retriever.retrieve(question, scope)
                    record["final_evidence"] = [asdict(e) for e in evidence]
                    record["retrieval_status"] = "found" if evidence else "empty"
            else:
                workflow = build_retrieval_workflow(
                    self.settings, client=self.client, artwork_to_record_ids=self.mapping,
                    observer=observer, lexical_processor=self.lexical,
                )
                context = build_turn_context(str(uuid4()), str(uuid4()),
                    common_pb2.ArtworkRef(artwork_id=case["artwork_id"], title=case["title"]), 1, history)
                result = await workflow.retrieve(RagRequest.from_core(context, question))
                if result.scope is not None:
                    if result.scope.search_scope != self.settings.search_scope:
                        raise ValueError("Resolved search scope differs from configuration")
                    if (self.settings.search_scope == SearchScope.ROOM
                            and (result.scope.room is None or asdict(result.scope.room) != case["room"])):
                        raise ValueError("Resolved room differs from scenario")
                    record["retrieval_scope"] = asdict(result.scope)
                record["final_evidence"] = [asdict(item) for item in result.evidence]
                record["retrieval_status"] = result.status.value
                record["sources"] = [item.source_label() for item in result.evidence]

            record["status"] = "completed"
            self._validate_evidence(record["final_evidence"], case)
            if record["final_evidence"] and not record["candidates"]:
                raise ValueError("Missing candidate ranking trace")
            if self.dataset.get("schema_version") == "gta-retrieval-cases-v2":
                if (record["retrieval_status"] not in ("found", "empty")
                        or (record["retrieval_status"] == "found") != bool(record["candidates"])):
                    raise ValueError("Invalid retrieval result for chunk evaluation")

        except asyncio.CancelledError:
            record["status"] = "cancelled"
            raise

        except TimeoutError:
            record["status"] = "timeout"
            record["error_type"] = "TimeoutError"

        except Exception as error:
            # 예외 원문에 입력이나 인증 정보가 포함될 수 있으므로 오류 종류만 남깁니다.
            record["status"] = "error"
            record["error_type"] = type(error).__name__

        finally:
            record["elapsed_ms"] = (time.monotonic() - start) * 1000
            self.last_record = record

        return record


class EvaluationInputError(ValueError):
    """CLI에 그대로 표시할 수 있는 고정된 평가 입력 안내."""


def validate_execution_cases(selected, mode):
    """새 dialogue는 재작성 검색 전용입니다. 생성된 선행 답변을 요구하는 사례는 거절합니다."""
    if mode not in ("retrieval", "dialogue"):
        raise EvaluationInputError("Unknown evaluation mode")
    if mode == "dialogue" and any(case.get("setup") or case.get("precondition") for case in selected):
        raise EvaluationInputError("dialogue is now rewrite-and-retrieve only; use independent cases "
                                   "without setup or preconditions")


async def run_case(dataset, case, backend, *, mode, turn_timeout=120, query_replay=None):
    """독립 질문 한 개를 실행합니다. 초기 해설·선행 답변·정답 이력은 사용하지 않습니다."""
    validate_execution_cases([case], mode)
    chunk_case = dataset.get("schema_version") == "gta-retrieval-cases-v2"
    public = input_context(case) if chunk_case else None
    messages = public["history"] if chunk_case else []
    history = DialogueHistory(max_messages=max(8, len(messages)))
    for message in messages:
        if message["role"] == "user":
            history.add_user(message["content"])
        else:
            history.add_assistant(message["content"])
    # The backend receives no qrels, gold groups, expected facts or annotations.
    backend_case = ({**public, "id": case["id"], "type": case["type"],
                     "scenario_id": case["scenario_id"]} if chunk_case else case)
    question = query_replay["retrieval_query"] if query_replay is not None else case["question"]
    if query_replay is not None and mode != "retrieval":
        raise EvaluationInputError("Query replay requires retrieval mode")
    backend.last_record = {}
    try:
        async with asyncio.timeout(turn_timeout):
            step = await backend.execute(backend_case, question, history)
    except TimeoutError:
        step = {**getattr(backend, "last_record", {}), "status": "timeout"}
    except asyncio.CancelledError:
        raise
    except Exception as error:
        step = {"status": "error", "error_type": type(error).__name__}
    # 출력 스키마에 답변 미생성·첫 텍스트 시간 미측정을 명시합니다.
    step.update(answer=None, first_text_ms=None, answer_generation=False)
    step.setdefault("candidates", [])
    step.setdefault("final_evidence", [])
    step.setdefault("retrieval_status", "not_run")
    if chunk_case:
        step.update(question=case["question"], original_query=case["question"],
                    history=input_context(case)["history"], input_context_sha256=context_digest(case),
                    query_reused=query_replay is not None)
        if query_replay is not None:
            step.update(retrieval_query=question, rewritten_query=query_replay["rewritten_query"],
                        origin="replayed_retrieval")
    return {**step, "case_id": case["id"], "question": case["question"],
            "steps": [{**step, "step_id": case["id"]}],
            "review": {"status": "not_applicable", "reason": "answer_generation_disabled"}}


async def run_suite(dataset, selected, backend, output, *, mode, settings, turn_timeout=120,
                    progress: Callable[[str, str | None], None] | None = None,
                    query_replay=None, query_source=None, repeat_index=1):
    """
    실행 조건을 담은 manifest를 기록하고 선택한 사례를 순차 실행해 JSONL로 저장합니다.
    사례별 실패도 남기고 다음 독립 사례로 진행하며, 취소·저장 오류는 호출자에게 전파합니다.
    선택적인 progress에는 실행 전 (case_id, None), 결과 저장·flush 후
    (case_id, status)를 전달합니다. 선행 턴은 별도 진행 개수로 세지 않습니다.
    """
    validate_execution_cases(selected, mode)
    if type(repeat_index) is not int or repeat_index < 1:
        raise EvaluationInputError("Repetition number must be positive")
    chunk_dataset = dataset.get("schema_version") == "gta-retrieval-cases-v2"
    if not chunk_dataset and settings.search_scope != SearchScope.ROOM:
        raise EvaluationInputError("Legacy evaluation supports room search only")
    if chunk_dataset and settings.retrieval_policy != "always":
        raise EvaluationInputError("Chunk evaluation requires retrieval-policy always")
    if query_replay is not None and (mode != "retrieval" or settings.rewrite_mode != "off"
                                     or set(query_replay) != {c["id"] for c in selected}):
        raise EvaluationInputError("Query replay requires raw retrieval and all selected queries")
    manifest = {"type": "manifest", "schema_version": "gta-evaluation-run-v1", "run_id": str(uuid4()),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "dataset_sha256": dataset["sha256"], "corpus_sha256": dataset["corpus_sha256"],
        "scenario_version": dataset["scenario_version"], "mode": mode,
        "search_scope": settings.search_scope.value,
        "history_policy": "empty", "answer_generation": False,
        "mode_semantics": "rewrite_retrieval_only" if mode == "dialogue" else "raw_retrieval_only",
        "expected_case_ids": [c["id"] for c in selected], "settings": public_settings(settings),
        "intro_policy": "disabled", "turn_timeout": turn_timeout, "repeat_index": repeat_index,
        "prompt_sha256": {"rewrite": digest(REWRITE_INSTRUCTIONS) if mode == "dialogue" else None}}
    if chunk_dataset:
        manifest.update(dataset_schema_version=dataset["schema_version"],
                        ranking_unit="chunk_id_first_occurrence", history_policy="fixed_per_case",
                        judgment_scope=dataset["cases"][0].get("judgment_scope", "room"),
                        evaluation_cutoff="ranked_candidates_before_final_k", query_source=query_source,
                        query_input_policy="replay" if query_replay is not None else "live",
                        input_context_sha256={c["id"]: context_digest(c) for c in selected})
    
    def write(row):
        """
        열린 출력 스트림에 JSONL 한 행을 쓰고 즉시 flush해 진행 기록을 남깁니다.
        """
        output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        output.flush()

    write(manifest)
    
    for case in selected:
        if progress is not None:
            progress(case["id"], None)
        kwargs = {"query_replay": query_replay[case["id"]]} if query_replay is not None else {}
        row = await run_case(dataset, case, backend, mode=mode, turn_timeout=turn_timeout, **kwargs)
        row["search_scope"] = settings.search_scope.value
        write({**row, "type": "case", "run_id": manifest["run_id"]})
        if progress is not None:
            progress(case["id"], row["status"])
