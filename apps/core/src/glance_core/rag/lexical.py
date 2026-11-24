"""
문서 적재와 질의에서 공유하는 한국어 BM25 입력 규칙입니다.

Core나 공급자 모듈을 import하지 않으므로 독립 적재 스크립트에서도 파일로
로드할 수 있습니다. 모델은 실제 토큰화 시에만 준비하며 인덱스를 만들지 않습니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import threading
import unicodedata
from copy import deepcopy
from pathlib import Path
from typing import Callable

BM25_FIELD = "bm25_text"
BM25_CONTRACT_KEY = "glance_bm25"
BM25_CORPUS_KEY = "glance_bm25_corpus"
BM25_INDEX_VERSION = "rag-bm25-v1"
TOKENIZER_RULES_VERSION = "gta-kiwi-v1"
SOURCE_TEMPLATE_VERSION = "title-and-search-body-v1"
BM25_INDEX_SCHEMA = {
    "type": "text",
    "tokenizer": "whitespace",
    "lowercase": False,
    "min_token_len": 1,
    "max_token_len": 512, # 한 토큰의 최대 문자 길이
    "stemmer": {"type": "none"},
    "stopwords": {},
    "scoring": True,
}

# 조사가 붙은 내용어는 기본형으로 맞추되 숫자·단위·부정 표현과 한자는 유지합니다.
# 문서 내 반복을 제거하지 않아 BM25의 TF를 보존합니다.
# NNG, NNP, NNB, NR: 일반명사, 고유명사, 의존명사, 수사
# VV, VA, VX: 동사, 형용사, 보조용언
# VCN: 부정 지정사
# MAG, XR: 일반부사, 어근
# SL, SH, SN: 알파벳, 외국어 표기, 한자, 숫자
_CONTENT_TAGS = frozenset({
    "NNG", "NNP", "NNB", "NR", "VV", "VA", "VX", "VCN", "MAG", "XR",
    "SL", "SH", "SN", "UN", "W_SERIAL",
})
_OVERRIDES_PATH = Path(__file__).with_name("lexical_overrides.json")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: object) -> str:
    """
    JSON 키 순서와 공백 표현을 통일합니다.
    """
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _overrides() -> tuple[dict[str, dict], str]:
    data = json.loads(_OVERRIDES_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != "gta-lexical-overrides-v1":
        raise ValueError("한국어 검색 표현 규칙의 schema_version이 올바르지 않습니다")
    
    if not isinstance(data.get("rules"), list):
        raise ValueError("한국어 검색 표현 rules는 배열이어야 합니다")
    
    rules, ids = {}, set()
    for rule in data["rules"]:
        if not isinstance(rule, dict) or any(
            not isinstance(rule.get(key), str) or not rule[key].strip()
            for key in ("id", "parent_doc_id", "source_text_sha256", "source_text", "search_text")
        ):
            raise ValueError("한국어 검색 표현 규칙에 필수 문자열이 없습니다")
        
        if rule["parent_doc_id"] in rules or rule["id"] in ids:
            raise ValueError("한국어 검색 표현 규칙의 문서나 ID가 중복되었습니다")
        
        if _hash(rule["source_text"]) != rule["source_text_sha256"]:
            raise ValueError("한국어 검색 표현 규칙의 원문 해시가 다릅니다")
        
        rules[rule["parent_doc_id"]] = rule
        ids.add(rule["id"])
    # JSON 줄바꿈·들여쓰기 차이가 플랫폼별 계약 불일치로 이어지지 않게 합니다.
    return rules, _hash(_canonical(data))


def get_bm25_contract() -> dict:
    """
    설치된 Tokenizer와 검색 규칙의 계약입니다. 모델을 초기화하지 않습니다.
    """
    _, overrides_hash = _overrides()
    try:
        kiwi_version = importlib.metadata.version("kiwipiepy")
        model_version = importlib.metadata.version("kiwipiepy_model")
    except importlib.metadata.PackageNotFoundError as error:
        raise ValueError("BM25 검색에 필요한 kiwipiepy와 모델 패키지를 설치하세요") from error
    
    return {
        "indexing_version": BM25_INDEX_VERSION,
        "field": BM25_FIELD,
        "source_template_version": SOURCE_TEMPLATE_VERSION,
        "tokenizer": {
            "name": "kiwi",
            "package_version": kiwi_version,
            "model_package_version": model_version,
            "rules_version": TOKENIZER_RULES_VERSION,
        },
        "overrides_sha256": overrides_hash,
        "index_schema": deepcopy(BM25_INDEX_SCHEMA),
    }


def is_hanja_only_body(text: str) -> bool:
    """
    한자와 숫자·기호로 된 본문의 검토 후보를 찾습니다. 번역 여부를 결정하지 않습니다.
    """
    names = [unicodedata.name(char, "") for char in text]

    return any(name.startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")) for name in names) and not any(
        "HANGUL" in name for name in names
    )


def bm25_index_matches(schema: object) -> bool:
    """
    Qdrant의 정규화된 payload_schema 표현을 검색 규칙과 대조합니다.
    """
    if not isinstance(schema, dict) or schema.get("data_type") != "text":
        return False
    params = schema.get("params")
    if not isinstance(params, dict):
        return False
    scoring = params.get("scoring")
    stemmer = params.get("stemmer")
    stopwords = params.get("stopwords")
    no_stopwords = stopwords is None or stopwords == {} or (
        isinstance(stopwords, dict)
        and set(stopwords).issubset({"languages", "custom"})
        and all(value in (None, []) for value in stopwords.values())
    )
    return (
        params.get("tokenizer") == BM25_INDEX_SCHEMA["tokenizer"]
        and params.get("lowercase") is False
        and type(params.get("min_token_len")) is int and params["min_token_len"] == 1
        and type(params.get("max_token_len")) is int and params["max_token_len"] == 512
        and (stemmer is None or stemmer == {"type": "none"})
        and no_stopwords
        and (scoring is True or scoring == {"type": "bm25"})
    )


class KiwiTextProcessor:
    """프로세서마다 Kiwi 하나를 재사용합니다. eager=True이면 문장을 분석하지 않고 객체만 미리 생성합니다."""

    def __init__(self, *, tokenizer_factory: Callable | None = None, eager: bool = False) -> None:
        self._tokenizer_factory = self._create_kiwi if tokenizer_factory is None else tokenizer_factory
        self._tokenizer = self._tokenizer_factory() if eager else None
        self._lock = threading.Lock()
        self._async_loop = None
        self._async_gate = None
        self._active_worker = None

    @staticmethod
    def _create_kiwi():
        from kiwipiepy import Kiwi

        return Kiwi(num_workers=1)

    @staticmethod
    def _normalize(text: str) -> str:
        if not isinstance(text, str):
            raise TypeError("BM25 입력은 문자열이어야 합니다")
        return " ".join(unicodedata.normalize("NFC", text).split())

    def query_text(self, text: str) -> str:
        text = self._normalize(text)
        if not text:
            return ""
        with self._lock:
            if self._tokenizer is None:
                self._tokenizer = self._tokenizer_factory()
            tokens = self._tokenizer.tokenize(text)
            forms = []
            for token in tokens:
                if token.tag.split("-", 1)[0] not in _CONTENT_TAGS:
                    continue

                form = self._normalize(token.form).lower()
                if form:
                    if any(len(part) > BM25_INDEX_SCHEMA["max_token_len"] for part in form.split()):
                        raise ValueError("BM25 토큰이 Qdrant 인덱스의 최대 길이 512자를 초과합니다")
                    
                    forms.append(form)

        return " ".join(forms)

    async def query_text_async(self, text: str) -> str:
        """
        query_text()를 스레드 풀에서 실행하고 BM25 검색용 토큰 문자열을 반환합니다.

        이 인스턴스의 비동기 호출은 하나의 이벤트 루프에서 사용해야 합니다.
        gate(세마포어)는 이 메서드가 제출하는 토큰화 작업을 한 번에 하나로 제한합니다.
        다른 호출은 gate에서 기다리며, 대기 중 취소되면 새 작업을 제출하지 않습니다.
        gate에서 대기하는 호출의 개수 자체에는 제한을 두지 않습니다.

        작업 제출 후 호출자가 취소되면 호출자에게 CancelledError를 전파합니다.
        asyncio.shield()는 호출자의 취소가 내부 Task에 전파되는 것을 막으므로,
        이미 제출한 토큰화 작업은 계속됩니다. 완료 콜백이 gate를 해제하며,
        결과는 취소된 호출자에게 반환하지 않습니다.
        """
        text = self._normalize(text)
        if not text:
            return ""
        loop = asyncio.get_running_loop()
        if self._async_loop is None:
            self._async_loop = loop
            self._async_gate = asyncio.Semaphore(1)
        elif self._async_loop is not loop:
            raise RuntimeError("Kiwi 비동기 processor는 하나의 event loop에서 공유하세요")
        
        gate = self._async_gate
        await gate.acquire()
        try:
            # worker는 프로세스 내부의 스레드 작업을 기다리는 asyncio.Task입니다.
            worker = asyncio.create_task(asyncio.to_thread(self.query_text, text))
        except BaseException:
            gate.release()
            raise

        self._active_worker = worker

        def finished(task):
            if self._active_worker is task:
                self._active_worker = None
            try:
                if not task.cancelled():
                    # 호출자가 취소되어도 예외를 확인해 미처리 Task 예외 경고를 방지합니다.
                    task.exception()
            finally:
                gate.release()

        worker.add_done_callback(finished)
        return await asyncio.shield(worker)

    def enrich_payload(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise TypeError("BM25 payload는 객체여야 합니다")
        
        for field in ("parent_doc_id", "title", "text", "text_hash"):
            if not isinstance(payload.get(field), str) or not payload[field].strip():
                raise ValueError(f"BM25 payload의 {field}가 비어 있습니다")
            
        original = payload["text"]
        if _hash(original) != payload["text_hash"]:
            raise ValueError("BM25 payload의 원문 해시가 다릅니다")
        
        rules, _ = _overrides()
        rule = rules.get(payload["parent_doc_id"])
        if rule is not None and (rule["source_text_sha256"] != payload["text_hash"] or rule["source_text"] != original):
            raise ValueError("승인된 한국어 검색 표현의 원문이 변경되었습니다")
        
        search_body = rule["search_text"] if rule else original
        source = self._normalize(payload["title"] + "\n" + search_body)
        text = self.query_text(source)

        if not text:
            raise ValueError("BM25 문서에 검색 가능한 토큰이 없습니다")
        
        result = deepcopy(payload)
        result[BM25_FIELD] = text
        result["bm25_source_text"] = source
        result["bm25"] = {
            "indexing_version": BM25_INDEX_VERSION,
            "tokenizer_rules_version": TOKENIZER_RULES_VERSION,
            "source_text_hash": payload["text_hash"],
            "search_text_hash": _hash(source),
            "bm25_text_hash": _hash(text),
            "token_count": len(text.split()),
            "override_id": rule["id"] if rule else None,
            "untranslated_hanja_only": rule is None and is_hanja_only_body(original),
        }
        return result


async def create_warmed_kiwi_processor() -> KiwiTextProcessor:
    """
    Startup 시점에서 실제 질의에 사용할 프로세서로 첫 형태소 분석까지 마칩니다.
    """
    processor = await asyncio.to_thread(KiwiTextProcessor, eager=True)
    await processor.query_text_async("안녕하세요")
    return processor
