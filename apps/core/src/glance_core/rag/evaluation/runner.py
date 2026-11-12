"""
운영 검색기와 RAG를 재사용하여 독립적인 시나리오 분기를 순차 실행합니다.

실제 선행 답변과 검색·생성 관찰 기록을 보존하며, 정답 근거는 모델에 전달하지 않습니다.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import aclosing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import quote

import httpx
from glance.v1 import common_pb2
from glance_core.orchestration.turn_context import DialogueHistory, build_turn_context

from ..adapters import QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from ..config import RagConfigurationError, RetrievalMode
from ..lexical import KiwiTextProcessor
from ..prompt import ANSWER_INSTRUCTIONS, REWRITE_INSTRUCTIONS
from ..runtime import build_rag_service, build_retriever
from ..schemas import RetrievalScope, SourcesFound, TextDelta
from .cases import digest


def public_settings(settings):
    """
    모델·검색 정책·후보 예산 등 결과 보고서에 공개할 실행 설정을 반환합니다.
    """
    # API 키나 개인 서버 주소가 섞이지 않도록 허용한 설정 이름만 명시합니다.
    names = ("retrieval_policy", "rewrite_mode", "retrieval_mode", "rerank_enabled",
             "dense_candidates", "bm25_candidates", "final_k", "rrf_k", "bm25_field",
             "bm25_k1", "bm25_b", "embedding_model", "embedding_dimensions", "llm_model",
             "rewrite_model", "decision_model", "min_decision_confidence", "timeout_seconds",
             "qdrant_collection")
    return {k: getattr(settings, k) for k in names}


class LiveBackend:
    """
    실제 검색·생성 호출과 시작 시 검증, HTTP 클라이언트 수명을 관리합니다.
    Qdrant는 조회만 하며, 주입받은 클라이언트의 종료 책임은 호출자에게 남깁니다.
    """

    def __init__(self, settings, dataset, corpus, mode, *, client=None):
        """
        실행 설정·평가 자료와 작품 매핑을 준비하며 외부 요청은 보내지 않습니다.
        클라이언트가 없으면 진입 시 직접 만들고 종료하며, Kiwi 분석기는 여러 턴에서 공유합니다.
        """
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
                build_rag_service(self.settings, client=self.client, artwork_to_record_ids=self.mapping,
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
        검색 후보의 ID·부모 문서·본문을 기준 KB와 대조하고 시나리오의 전시실 범위를 검사합니다.
        """
        for row in rows:
            expected = self.corpus.get(row["chunk_id"])
            if (not expected or expected["parent_doc_id"] != row["parent_doc_id"]
                    or expected["text"] != row["text"] or case["room"] not in row["rooms"]):
                raise ValueError("Returned evidence differs from pinned corpus or room")

    async def execute(self, case, question, history, *, auto=False):
        """
        한 턴의 실제 검색 또는 RAG를 실행하고 답변·출처·근거·시간을 기록합니다.
        자동 해설은 사전 문안을 우선 사용하고 미적중 시 항상 검색·재작성 끔으로 실행합니다.
        history는 읽기만 하며 오류·시간 초과는 상태로 반환하고 취소는 전파합니다.
        중단된 턴의 부분 결과도 last_record에 남겨 상위 실행기가 확인할 수 있게 합니다.
        """
        start = time.monotonic()
        record = {"question": question, "history": [
            {"role": "user" if m.role == common_pb2.DIALOGUE_ROLE_USER else "assistant", "text": m.text}
            for m in history.snapshot()], "events": [], "answer": "", "sources": [],
            "candidates": [], "final_evidence": [], "retrieval_status": "not_run",
            "first_text_ms": None, "status": "running", "origin": "live_rag"}
        
        def observer(kind, data):
            """
            관찰 이벤트를 경과 시간과 함께 보존하고 검색 후보·최종 근거·사전 해설 적중을 기록합니다.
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
            elif kind == "auto_commentary" and data["status"] == "hit":
                record["origin"] = "precomputed"
                record["retrieval_status"] = "precomputed"
        try:
            if self.mode == "retrieval":
                async with asyncio.timeout(self.settings.timeout_seconds):
                    scope = await QdrantRoomScopeResolver(self.settings, self.client).resolve(
                        RetrievalScope(case["artwork_id"], (case["artwork_id"],)))
                    
                    if asdict(scope.room) != case["room"]:
                        raise ValueError("Resolved room differs from scenario")
                    
                    retriever = build_retriever(self.settings, client=self.client, observer=observer,
                                               lexical_processor=self.lexical)
                    evidence = await retriever.retrieve(question, scope)
                    record["final_evidence"] = [asdict(e) for e in evidence]
                    record["retrieval_status"] = "found" if evidence else "empty"
            else:
                settings = replace(self.settings, retrieval_policy="always", rewrite_mode="off") if auto else self.settings
                service = build_rag_service(settings, client=self.client, artwork_to_record_ids=self.mapping,
                                            observer=observer, lexical_processor=self.lexical)
                context = build_turn_context(str(uuid4()), str(uuid4()),
                    common_pb2.ArtworkRef(artwork_id=case["artwork_id"], title=case["title"]), 1, history)
                
                async with aclosing(service.stream_answer(context, question, is_auto_commentary=auto)) as stream:
                    async for event in stream:
                        if isinstance(event, TextDelta):
                            if record["first_text_ms"] is None:
                                record["first_text_ms"] = (time.monotonic() - start) * 1000
                            record["answer"] += event.text
                            if len(record["answer"]) > 12000:
                                raise ValueError("Evaluation answer limit exceeded")
                            
                        elif isinstance(event, SourcesFound):
                            record["sources"].extend(event.sources)

                if not record["answer"].strip():
                    raise ValueError("Empty generated answer")
                
            record["status"] = "completed"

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


def precondition(case, answers):
    """
    지정된 선행 답변에 단어 묶음이 포함되는지 부분 문자열로 검사합니다.
    묶음 사이는 AND, 같은 묶음의 단어 사이는 OR이며 의미 판정을 대신하지 않습니다.
    적용한 규칙·일치 표현과 사람 검토 필요성을 결과에 남깁니다.
    """
    condition = case.get("precondition")
    if not condition:
        return {"passed": True, "method": "none"}
    text = answers.get(condition["after"], "")
    matches = [[term for term in terms if term in text] for terms in condition["all_of_any"]]

    return {"passed": all(matches), "method": "lexical_gate_not_semantic_judgment",
            "after": condition["after"], "matches": matches, "rule": condition["all_of_any"],
            "requires_human_review": True}


async def run_case(dataset, case, backend, *, mode, turn_timeout=120):
    """
    평가 대상마다 독립 이력을 만들고 필요한 선행 턴을 재현한 뒤 대상 질문을 실행합니다.
    시간 제한은 턴마다 적용하며, 정상 완료한 실제 답변만 history에 추가합니다.
    선행 실행 실패는 blocked, 전제 검사 실패는 precondition_unmet으로 기록합니다.
    선행 출력은 보존하되 대상 질문의 지표에 중복 집계하지 않습니다.
    """
    history, answers, steps = DialogueHistory(), {}, []
    by_id = {c["id"]: c for c in dataset["cases"]}
    chain = ([*case["setup"], case["id"]] if mode == "dialogue" else [case["id"]])
    result = {"case_id": case["id"], "question": case["question"], "steps": steps, "status": "blocked",
              "candidates": [], "final_evidence": [], "retrieval_status": "not_run",
              "answer": "", "review": {"status": "unreviewed", "supported_facts": None,
                  "uncertainty_disclosed": None, "inference_grounded": None, "already_answered": None}}
    
    for key in chain:
        current = case if key == "intro" else by_id[key]
        gate = precondition(current, answers) if mode == "dialogue" and key != "intro" else {"passed": True, "method": "none"}
        if not gate["passed"]:
            result.update(status="precondition_unmet", failed_step=key, precondition=gate)
            return result
        
        question = f"{case['title']}에 대해 짧게 소개해 주세요." if key == "intro" else current["question"]
        backend.last_record = {}

        try:
            async with asyncio.timeout(turn_timeout):
                step = await backend.execute(current, question, history, auto=key == "intro")

        except TimeoutError:
            step = {**getattr(backend, "last_record", {}), "status": "timeout"}

        except asyncio.CancelledError:
            raise

        except Exception as error:
            step = {"status": "error", "error_type": type(error).__name__}

        step = {**step, "step_id": key, "precondition": gate}
        steps.append(step)

        if step["status"] != "completed":
            result.update(status=step["status"] if key == case["id"] else "blocked", failed_step=key)
            return result
        
        answers[key] = step["answer"]
        if mode == "dialogue":
            if key != "intro":
                history.add_user(question)
            history.add_assistant(step["answer"])

        if key == case["id"]:
            result.update({k: v for k, v in step.items() if k not in ("step_id", "precondition")})
            result["precondition"] = gate

    return result


async def run_suite(dataset, selected, backend, output, *, mode, settings, turn_timeout=120):
    """
    실행 조건을 담은 manifest를 기록하고 선택한 사례를 순차 실행해 JSONL로 저장합니다.
    사례별 실패도 남기고 다음 독립 사례로 진행하며, 취소·저장 오류는 호출자에게 전파합니다.
    """
    manifest = {"type": "manifest", "schema_version": "gta-evaluation-run-v1", "run_id": str(uuid4()),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "dataset_sha256": dataset["sha256"], "corpus_sha256": dataset["corpus_sha256"],
        "scenario_version": dataset["scenario_version"], "mode": mode,
        "history_policy": "empty" if mode == "retrieval" else "isolated_replay_actual_answers",
        "expected_case_ids": [c["id"] for c in selected], "settings": public_settings(settings),
        "intro_policy": "precomputed_first_then_always_off", "turn_timeout": turn_timeout,
        "prompt_sha256": {"answer": digest(ANSWER_INSTRUCTIONS), "rewrite": digest(REWRITE_INSTRUCTIONS)}}
    
    def write(row):
        """
        열린 출력 스트림에 JSONL 한 행을 쓰고 즉시 flush해 진행 기록을 남깁니다.
        """
        output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        output.flush()

    write(manifest)
    
    for case in selected:
        row = await run_case(dataset, case, backend, mode=mode, turn_timeout=turn_timeout)
        write({**row, "type": "case", "run_id": manifest["run_id"]})
