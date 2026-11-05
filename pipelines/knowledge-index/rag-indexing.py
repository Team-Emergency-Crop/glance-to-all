# /// script
# requires-python = ">=3.11"
# dependencies = ["qdrant-client==1.20.0", "kiwipiepy==0.24.1", "tqdm==4.67.3"]
# ///
"""완료된 청크·임베딩을 검증하고 Qdrant Collection에 적재한 뒤 전체 결과를 대조합니다.

Qdrant는 docker compose up -d qdrant로 먼저 실행합니다.
기본 실행: uv run --script pipelines/knowledge-index/rag-indexing.py
임베딩 API 호출, artwork_id 생성, 기존 Collection 삭제는 수행하지 않습니다.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

from tqdm import tqdm

# ---------------------------------------------------------------------------
# 1. 공통 규칙: 전처리의 엄격한 JSON·해시·파일 저장 함수를 재사용합니다.
# ---------------------------------------------------------------------------
SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[2]
ARTIFACTS = ROOT / "data/artifacts/knowledge-index"
INDEXING_VERSION = "rag-indexing-v1"
# 다른 프로젝트의 point와 충돌하지 않도록 이름 공간과 ID 생성 규칙을 고정합니다.
POINT_NAMESPACE = uuid5(NAMESPACE_URL, "urn:glance-to-all:rag:chunk:v1")
PAYLOAD_INDEXES = (
    "chunk_id", "parent_doc_id", "doc_type", "metadata.record_ids",
    "metadata.rooms[].gallery", "metadata.rooms[].room",
)
BM25_CORPUS_KEY = "glance_bm25_corpus"
_LEXICAL_MODULE = None


def load_lexical():
    """Core 전체 패키지 대신 독립적인 공통 토큰화 모듈만 읽습니다."""
    global _LEXICAL_MODULE
    if _LEXICAL_MODULE is None:
        path = ROOT / "apps/core/src/glance_core/rag/lexical.py"
        spec = importlib.util.spec_from_file_location("gta_rag_lexical", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("공통 BM25 토큰화 모듈을 찾을 수 없습니다.")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _LEXICAL_MODULE = module
    return _LEXICAL_MODULE


def load_helpers():
    """전처리 CLI를 실행하지 않고 순수 검증·저장 함수만 가져옵니다."""
    spec = importlib.util.spec_from_file_location(
        "gta_indexing_preprocessing", SCRIPT.with_name("rag-preprocessing.py")
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("같은 폴더에 rag-preprocessing.py가 필요합니다.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


common = load_helpers()
require = common.require
sha256 = common.sha256


def render_json(value: object) -> str:
    """보고서에 한국어를 보존하고 비표준 숫자를 쓰지 않습니다."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def point_id(chunk_id: str) -> str:
    """벡터가 같아도 서로 다른 chunk_id는 다른 Qdrant point로 저장합니다."""
    return str(uuid5(POINT_NAMESPACE, chunk_id))


def read_jsonl(raw: bytes, label: str) -> list[dict]:
    """빈 행·중복 JSON 키·잘못된 숫자를 거부하고 오류의 행 번호를 표시합니다."""
    rows = []
    require(bool(raw.splitlines()), f"{label}: 입력이 비어 있습니다.")
    for number, line in enumerate(raw.splitlines(), 1):
        try:
            row = common.strict_json(line.decode("utf-8"))
            require(isinstance(row, dict), "JSON 객체가 필요합니다.")
            rows.append(row)
        except ValueError as error:
            raise ValueError(f"{label} {number}행: {error}") from None
    return rows


def vector_values(value: object, dimensions: int) -> list[float]:
    """길이·숫자 타입·유한수·영벡터를 검사합니다."""
    require(isinstance(value, list) and len(value) == dimensions, "벡터 차원 오류")
    require(all(type(v) in (int, float) for v in value), "벡터에는 숫자만 허용합니다.")
    try:
        vector = [float(v) for v in value]
    except OverflowError:
        raise ValueError("벡터가 float 범위를 벗어났습니다.") from None
    require(all(math.isfinite(v) for v in vector), "벡터에 NaN/Infinity가 있습니다.")
    norm = math.hypot(*vector)
    require(math.isfinite(norm) and norm > 0, "벡터 크기가 유효하지 않습니다.")
    return vector


# ---------------------------------------------------------------------------
# 2. 입력 결합: API 연결 전에 완료 보고서·파일 해시·ID 집합을 모두 확인합니다.
# ---------------------------------------------------------------------------
def prepare_points(
    chunks_raw: bytes, embeddings_raw: bytes, report_raw: bytes, *, progress: bool,
    with_bm25: bool = False, lexical_processor=None,
):
    """순서에 의존하지 않고 chunk_id로 결합하며 원래 청크의 모든 필드를 payload에 보존합니다."""
    report = common.strict_json(report_raw.decode("utf-8"))
    require(isinstance(report, dict), "임베딩 보고서 형식 오류")
    require(
        report.get("status") == "completed" and report.get("output_published") is True,
        "완료된 임베딩 보고서가 필요합니다.",
    )
    require(report.get("errors") == [], "임베딩 보고서에 오류가 있습니다.")
    require(
        isinstance(report.get("input"), dict)
        and report["input"].get("sha256") == sha256(chunks_raw),
        "청크 파일과 임베딩 보고서의 입력 해시가 다릅니다.",
    )
    require(
        isinstance(report.get("output"), dict)
        and report["output"].get("sha256") == sha256(embeddings_raw),
        "벡터 파일과 임베딩 보고서의 출력 해시가 다릅니다.",
    )
    config = report.get("settings")
    require(isinstance(config, dict), "임베딩 settings가 없습니다.")
    dimensions = config.get("dimensions")
    require(
        config.get("embedding_model") == "text-embedding-3-small"
        and config.get("provider") == "openai",
        "지원하지 않는 임베딩 모델/공급자입니다.",
    )
    require(
        type(dimensions) is int and 1 <= dimensions <= 1536, "임베딩 차원 설정 오류"
    )
    common.string(
        config.get("embedding_model_version"), "embedding_model_version", nullable=True
    )
    contract = {
        "indexing_version": INDEXING_VERSION,
        "embedding_model": config["embedding_model"],
        "embedding_model_version": config.get("embedding_model_version"),
        "dimensions": dimensions,
        "distance": "Cosine",
        "point_id_namespace": str(POINT_NAMESPACE),
    }
    chunks = read_jsonl(chunks_raw, "청크")
    embeddings = read_jsonl(embeddings_raw, "임베딩")
    by_id = {}
    for row in embeddings:
        common.string(row.get("chunk_id"), "embedding.chunk_id")
        require(row["chunk_id"] not in by_id, "임베딩에 중복 chunk_id가 있습니다.")
        require(row.get("schema_version") == "gta-embedding-v1", "임베딩 스키마 오류")
        require(
            row.get("embedding_version")
            == report.get("embedding_version")
            == "rag-embedding-v1",
            "임베딩 버전 오류",
        )
        require(
            row.get("embedding_model") == contract["embedding_model"]
            and row.get("embedding_model_version")
            == contract["embedding_model_version"]
            and type(row.get("dimensions")) is int
            and row["dimensions"] == dimensions,
            "임베딩 행과 모델 설정이 다릅니다.",
        )
        by_id[row["chunk_id"]] = row
    if with_bm25 and lexical_processor is None:
        lexical_processor = load_lexical().KiwiTextProcessor()
    points, seen = [], set()
    for row in tqdm(chunks, desc="색인 입력 검증", unit="청크", disable=not progress):
        require(row.get("schema_version") == "gta-chunk-v1", "청크 스키마 오류")
        for field in ("chunk_id", "parent_doc_id", "title", "text", "embedding_text"):
            common.string(row.get(field), field)
        cid = row["chunk_id"]
        require(cid not in seen, "청크에 중복 chunk_id가 있습니다.")
        require(cid in by_id, f"벡터가 없는 청크입니다: {cid}")
        require(row.get("doc_type") in ("exhibit", "background"), "doc_type 오류")
        require(isinstance(row.get("metadata"), dict), "metadata가 없습니다.")
        common.string_list(
            row["metadata"].get("record_ids"), "metadata.record_ids", nonempty=True
        )
        provenance = row.get("provenance")
        require(
            isinstance(provenance, dict)
            and provenance.get("preprocessing_status") == "completed"
            and provenance.get("indexable") is True,
            "정제 완료·indexable=true인 청크만 적재합니다.",
        )
        for field in ("text", "embedding_text"):
            require(
                row.get(field + "_hash") == sha256(row[field]),
                f"{cid}: {field} 해시 오류",
            )
        vector_row = by_id[cid]
        require(
            vector_row.get("embedding_text_hash") == row["embedding_text_hash"],
            f"{cid}: 벡터의 입력 해시가 다릅니다.",
        )
        payload = deepcopy(row)
        # record_ids를 유지하며 확정되지 않은 artwork_id를 만들지 않습니다.
        payload["embedding"] = {
            "model": contract["embedding_model"],
            "model_version": contract["embedding_model_version"],
            "dimensions": dimensions,
        }
        payload["indexing_version"] = INDEXING_VERSION
        if with_bm25:
            payload = lexical_processor.enrich_payload(payload)
        points.append(
            {
                "id": point_id(cid),
                "vector": vector_values(vector_row.get("embedding"), dimensions),
                "payload": payload,
            }
        )
        seen.add(cid)
    require(seen == set(by_id), "입력에 없는 추가 벡터가 있습니다.")
    require(len({p["id"] for p in points}) == len(points), "point UUID 충돌")
    summary = report.get("summary")
    require(
        isinstance(summary, dict)
        and summary.get("input_chunks") == len(points)
        and summary.get("ready_chunks") == len(points)
        and summary.get("failed_chunks") == 0
        and summary.get("pending_chunks") == 0,
        "임베딩 보고서의 완료 개수가 입력과 다릅니다.",
    )
    return points, contract


# ---------------------------------------------------------------------------
# 3. Qdrant 어댑터: 실제 SDK는 실행 시에만 읽고 테스트에서는 대역을 주입합니다.
# ---------------------------------------------------------------------------
class QdrantStore:
    """REST 기반 SDK로 서버에 연결합니다. 로컬 파일 DB나 임베딩 추론을 사용하지 않습니다."""

    def __init__(self, url: str, timeout: int):
        from qdrant_client import QdrantClient, models

        self.models = models
        self.client = QdrantClient(
            url=url,
            api_key=os.environ.get("QDRANT_API_KEY") or None,
            timeout=timeout,
            prefer_grpc=False,
            cloud_inference=False,
        )

    def info(self, collection: str) -> dict | None:
        """Collection이 없을 때만 None을 반환하고 통신 실패는 상위로 전달합니다."""
        if not self.client.collection_exists(collection):
            return None
        return self.client.get_collection(collection).model_dump(mode="json")

    def create(self, collection: str, contract: dict, *, bm25_contract=None, bm25_corpus=None) -> None:
        """모델 계약을 Collection metadata에 넣어 다른 모델의 벡터 혼합을 방지합니다."""
        metadata = {"glance_index": contract}
        if bm25_contract is not None:
            metadata[load_lexical().BM25_CONTRACT_KEY] = bm25_contract
            metadata[BM25_CORPUS_KEY] = bm25_corpus
        require(
            self.client.create_collection(
                collection_name=collection,
                vectors_config=self.models.VectorParams(
                    size=contract["dimensions"], distance=self.models.Distance.COSINE
                ),
                metadata=metadata,
            ),
            "Collection 생성이 완료되지 않았습니다.",
        )

    def scroll_ids(self, collection: str, offset):
        """기존 ID만 조회해 이전 청킹 결과나 다른 데이터가 섞여 있는지 확인합니다."""
        rows, next_offset = self.client.scroll(
            collection_name=collection,
            limit=256,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        return [str(row.id) for row in rows], next_offset

    def create_index(self, collection: str, field: str) -> None:
        """실제 필터에 쓸 keyword payload 인덱스를 생성하고 완료까지 기다립니다."""
        result = self.client.create_payload_index(
            collection_name=collection,
            field_name=field,
            field_schema=self.models.PayloadSchemaType.KEYWORD,
            wait=True,
        )
        require(
            result.status == self.models.UpdateStatus.COMPLETED,
            "payload 인덱스 생성 미완료",
        )

    def upsert(self, collection: str, points: list[dict]) -> None:
        """같은 UUID에 덮어쓰므로 배치가 일부 처리된 뒤 재실행해도 point가 늘지 않습니다."""
        result = self.client.upsert(
            collection_name=collection,
            points=[self.models.PointStruct(**p) for p in points],
            wait=True,
        )
        require(
            result.status == self.models.UpdateStatus.COMPLETED,
            "upsert 완료를 확인하지 못했습니다.",
        )

    def set_bm25_metadata(self, collection: str, metadata: dict) -> None:
        require(self.client.update_collection(collection_name=collection, metadata=metadata),
                "BM25 Collection metadata 갱신이 완료되지 않았습니다.")

    def create_bm25_index(self, collection: str) -> None:
        lexical = load_lexical()
        result = self.client.create_payload_index(
            collection_name=collection,
            field_name=lexical.BM25_FIELD,
            field_schema=self.models.TextIndexParams(**lexical.BM25_INDEX_SCHEMA),
            wait=True,
        )
        require(result.status == self.models.UpdateStatus.COMPLETED,
                "BM25 full-text 인덱스 생성 미완료")

    def retrieve(self, collection: str, ids: list[str]) -> list[dict]:
        """적재된 payload와 벡터를 가져와 원본 입력과 대조합니다."""
        return [
            row.model_dump(mode="json")
            for row in self.client.retrieve(
                collection_name=collection,
                ids=ids,
                with_payload=True,
                with_vectors=True,
            )
        ]

    def count(self, collection: str) -> int:
        """근사 통계 대신 실제 point 개수를 확인합니다."""
        return self.client.count(collection_name=collection, exact=True).count

    def close(self) -> None:
        """SDK 연결 자원을 정리합니다."""
        self.client.close()


# ---------------------------------------------------------------------------
# 4. Collection 보호·검증: 기존 데이터를 삭제하지 않고 호환성·ID·내용을 검사합니다.
# ---------------------------------------------------------------------------
def ensure_collection(store, name: str, contract: dict, points: list[dict], *, bm25_contract=None, bm25_corpus=None) -> dict:
    """동일 모델의 빈/부분 Collection만 재사용하며 오래된 point가 있으면 쓰기 전에 중단합니다."""
    info = store.info(name)
    created = info is None
    if created:
        if bm25_contract is None:
            store.create(name, contract)
        else:
            store.create(name, contract, bm25_contract=bm25_contract, bm25_corpus=bm25_corpus)
        info = store.info(name)
    require(isinstance(info, dict), "Collection 정보를 읽지 못했습니다.")
    config = info.get("config", {})
    params = config.get("params", {})
    vectors = params.get("vectors")
    require(
        isinstance(vectors, dict)
        and vectors.get("size") == contract["dimensions"]
        and vectors.get("distance") == "Cosine"
        and not vectors.get("multivector_config")
        and not params.get("sparse_vectors"),
        "Collection 벡터 설정이 다릅니다. 새 --collection을 사용하세요.",
    )
    require(
        (config.get("metadata") or {}).get("glance_index") == contract,
        "Collection 모델/ID 계약이 다릅니다. 새 --collection을 사용하세요.",
    )
    lexical = load_lexical()
    metadata = config.get("metadata") or {}
    schema = info.get("payload_schema") or {}
    if bm25_contract is None:
        require(lexical.BM25_CONTRACT_KEY not in metadata and lexical.BM25_FIELD not in schema,
                "BM25 Collection에 Dense-only upsert를 할 수 없습니다. --with-bm25를 사용하세요.")
    else:
        require(isinstance(bm25_corpus, dict), "BM25 입력 fingerprint가 없습니다.")
        if lexical.BM25_CONTRACT_KEY in metadata:
            require(metadata[lexical.BM25_CONTRACT_KEY] == bm25_contract,
                    "BM25 토크나이저·검색 규칙이 다릅니다. 새 --collection을 사용하세요.")
        if BM25_CORPUS_KEY in metadata:
            existing_corpus = metadata[BM25_CORPUS_KEY]
            require(isinstance(existing_corpus, dict)
                    and existing_corpus.get("status") in (None, "building", "ready")
                    and all(existing_corpus.get(key) == bm25_corpus.get(key)
                            for key in ("chunks_sha256", "embeddings_sha256", "point_count")),
                    "BM25 입력 fingerprint가 다릅니다. 새 --collection을 사용하세요.")
        if lexical.BM25_FIELD in schema:
            require(lexical.bm25_index_matches(schema[lexical.BM25_FIELD]),
                    "BM25 full-text 인덱스 설정이 다릅니다. 새 --collection을 사용하세요.")
    expected = {p["id"] for p in points}
    existing, offsets, offset = set(), set(), None
    while True:
        ids, next_offset = store.scroll_ids(name, offset)
        require(
            not set(ids).difference(expected),
            "현재 입력에 없는 point가 Collection에 있습니다. 삭제하지 않고 중단합니다. 새 --collection을 사용하세요.",
        )
        require(not existing.intersection(ids), "Collection 조회 중 ID가 중복됐습니다.")
        existing.update(ids)
        if next_offset is None:
            break
        require(
            str(next_offset) not in offsets, "Collection 페이지 offset이 반복됩니다."
        )
        offsets.add(str(next_offset))
        offset = next_offset
    for field in PAYLOAD_INDEXES:
        require(
            field not in schema or schema[field].get("data_type") == "keyword",
            f"{field} payload 인덱스 타입이 다릅니다.",
        )
    for field in PAYLOAD_INDEXES:
        if field not in schema:
            store.create_index(name, field)
    if bm25_contract is not None:
        # 재실행도 쓰기 전에 준비 상태를 내립니다. 부분 적재를 검색 가능한 전체 색인으로 보이지 않게 합니다.
        store.set_bm25_metadata(name, {
            **metadata,
            lexical.BM25_CONTRACT_KEY: bm25_contract,
            BM25_CORPUS_KEY: {**bm25_corpus, "status": "building"},
        })
        if lexical.BM25_FIELD not in schema:
            store.create_bm25_index(name)
        refreshed = store.info(name)
        require(lexical.bm25_index_matches((refreshed.get("payload_schema") or {}).get(lexical.BM25_FIELD)),
                "BM25 full-text 인덱스 생성 결과가 계약과 다릅니다.")
    return {"created": created, "existing_points": len(existing)}


def verify_points(expected: list[dict], actual: list[dict], dimensions: int) -> None:
    """Cosine 저장 시 정규화·float32 반올림을 고려하며 payload는 정확히 비교합니다."""
    by_id = {str(row["id"]): row for row in actual}
    require(
        len(by_id) == len(actual) == len(expected)
        and set(by_id) == {p["id"] for p in expected},
        "적재 후 point ID가 누락되거나 중복됐습니다.",
    )
    for point in expected:
        row = by_id[point["id"]]
        require(
            row.get("payload") == point["payload"], f"payload 불일치: {point['id']}"
        )
        stored = vector_values(row.get("vector"), dimensions)
        norm = math.hypot(*point["vector"])
        require(
            all(
                math.isclose(a / norm, b, rel_tol=1e-4, abs_tol=1e-5)
                for a, b in zip(point["vector"], stored, strict=True)
            ),
            f"저장 벡터 불일치: {point['id']}",
        )


# ---------------------------------------------------------------------------
# 5. 실행·보고서: 실패 시 남은 point는 다음 실행에서 같은 ID로 다시 upsert합니다.
# ---------------------------------------------------------------------------
def validate_paths(args) -> None:
    """보고서가 입력·원본·코드를 덮어쓰지 않도록 검사합니다."""
    destination = args.report.resolve()
    require(
        destination.suffix == ".json"
        and not destination.is_relative_to(ROOT / "data/raw"),
        "보고서는 data/raw 밖의 .json 파일이어야 합니다.",
    )
    for source in (args.chunks, args.embeddings, args.embedding_report):
        require(
            destination != source.resolve()
            and not (
                destination.exists()
                and source.exists()
                and destination.samefile(source)
            ),
            "보고서 경로가 입력과 겹칩니다.",
        )
    require(
        args.dry_run or args.overwrite or not destination.exists(),
        "보고서가 이미 있습니다. --overwrite는 보고서 갱신만 허용합니다.",
    )
    url = urlsplit(args.url)
    require(
        url.scheme in ("http", "https")
        and bool(url.hostname)
        and not url.username
        and not url.password
        and not url.query
        and not url.fragment
        and url.path in ("", "/"),
        "Qdrant URL은 인증정보·쿼리·경로가 없는 http(s) 주소여야 합니다.",
    )
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.collection) is not None,
        "Collection 이름은 영문·숫자·밑줄·하이픈만 허용합니다.",
    )
    require(
        1 <= args.batch_size <= 256 and args.timeout > 0,
        "batch-size는 1~256, timeout은 양수여야 합니다.",
    )


def run(args, *, store=None, lexical_processor=None) -> int:
    """입력 전체 검증 뒤에만 서버에 연결합니다. store 주입은 외부 API 없는 테스트용입니다."""
    if args.embedding_report is None:
        args.embedding_report = args.embeddings.with_name("embedding-report.json")
    validate_paths(args)
    report = {
        "indexing_version": INDEXING_VERSION,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "target": {"url": args.url, "collection": args.collection},
        "errors": [],
        "upserted_points": 0,
        "verified_points": 0,
        "batches": [],
    }
    owned, initialized, active_ids = None, False, []
    code = 2
    phase = "input_validation"
    try:
        raw = [
            p.read_bytes()
            for p in (args.chunks, args.embeddings, args.embedding_report)
        ]
        report["inputs"] = {
            label: {"path": str(path.resolve()), "sha256": sha256(data)}
            for label, path, data in zip(
                ("chunks", "embeddings", "embedding_report"),
                (args.chunks, args.embeddings, args.embedding_report),
                raw,
                strict=True,
            )
        }
        points, contract = prepare_points(*raw, progress=not args.no_progress,
                                         with_bm25=args.with_bm25, lexical_processor=lexical_processor)
        bm25_contract, bm25_corpus = None, None
        if args.with_bm25:
            bm25_contract = load_lexical().get_bm25_contract()
            bm25_corpus = {"chunks_sha256": sha256(raw[0]), "embeddings_sha256": sha256(raw[1]),
                           "point_count": len(points), "status": "building"}
            report["bm25"] = {
                "contract": bm25_contract,
                "corpus": bm25_corpus,
                "overrides_applied": [{"chunk_id": p["payload"]["chunk_id"],
                                       "override_id": p["payload"]["bm25"]["override_id"]}
                                      for p in points if p["payload"]["bm25"]["override_id"]],
                "untranslated_hanja_only": sorted({p["payload"]["parent_doc_id"] for p in points
                                                   if p["payload"]["bm25"]["untranslated_hanja_only"]}),
            }
        report.update(
            settings=contract,
            input_points=len(points),
            payload_indexes=[*PAYLOAD_INDEXES, *([load_lexical().BM25_FIELD] if args.with_bm25 else [])],
        )
        if args.dry_run:
            report["status"] = "dry_run"
        else:
            # 먼저 보고서 경로를 확인합니다. Collection 쓰기는 이후에 시작합니다.
            report["status"] = "running"
            common.write_outputs(
                [(args.report, render_json(report))], overwrite=args.overwrite
            )
            initialized = True
            phase = "collection"
            if store is None:
                owned = QdrantStore(args.url, args.timeout)
                store = owned
            report["collection"] = ensure_collection(
                store, args.collection, contract, points, bm25_contract=bm25_contract, bm25_corpus=bm25_corpus
            )
            with tqdm(
                total=len(points),
                desc="Qdrant 적재·검증",
                unit="point",
                disable=args.no_progress,
            ) as bar:
                for start in range(0, len(points), args.batch_size):
                    batch = points[start : start + args.batch_size]
                    active_ids = [p["payload"]["chunk_id"] for p in batch]
                    phase = "upsert"
                    store.upsert(args.collection, batch)
                    report["upserted_points"] += len(batch)
                    phase = "verification"
                    verify_points(
                        batch,
                        store.retrieve(args.collection, [p["id"] for p in batch]),
                        contract["dimensions"],
                    )
                    report["verified_points"] += len(batch)
                    report["batches"].append(
                        {
                            "batch_index": len(report["batches"]),
                            "points": len(batch),
                            "status": "verified",
                        }
                    )
                    common.write_outputs(
                        [(args.report, render_json(report))], overwrite=True
                    )
                    active_ids = []
                    bar.update(len(batch))
            phase = "final_count"
            count = store.count(args.collection)
            require(count == len(points), "Collection 전체 point 수가 입력과 다릅니다.")
            if bm25_contract is not None:
                phase = "bm25_publication"
                metadata = store.info(args.collection)["config"]["metadata"]
                require(metadata.get(load_lexical().BM25_CONTRACT_KEY) == bm25_contract,
                        "적재 중 BM25 검색 규칙이 변경되었습니다.")
                require(metadata.get(BM25_CORPUS_KEY) == bm25_corpus,
                        "적재 중 BM25 입력 fingerprint가 변경되었습니다.")
                ready_corpus = {**bm25_corpus, "status": "ready"}
                store.set_bm25_metadata(args.collection, {**metadata, BM25_CORPUS_KEY: ready_corpus})
                report["bm25"]["corpus"] = ready_corpus
            report.update(status="completed", collection_points=count)
        code = 0
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        report["errors"].append(
            {
                "phase": phase,
                "chunk_ids": active_ids,
                "error": "사용자가 중단했습니다. 같은 Collection으로 재실행할 수 있습니다.",
            }
        )
        code = 130
    except Exception as error:  # noqa: BLE001 - SDK/통신 오류도 실패 보고서에 기록합니다.
        message = str(error)
        key = os.environ.get("QDRANT_API_KEY")
        if key:
            message = message.replace(key, "[REDACTED]")
        report["status"] = "failed"
        report["errors"].append(
            {
                "phase": phase,
                "chunk_ids": active_ids,
                "error": " ".join(message.split())[:1500],
            }
        )
    finally:
        if owned is not None:
            try:
                owned.close()
            except Exception:  # noqa: BLE001 - 연결 종료 오류로 보고서를 잃지 않습니다.
                report.setdefault("warnings", []).append("Qdrant 연결 정리 실패")
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    if not args.dry_run:
        common.write_outputs(
            [(args.report, render_json(report))],
            overwrite=initialized or args.overwrite,
        )
    for error in report["errors"]:
        print(f"색인 오류 ({error['phase']}): {error['error']}", file=sys.stderr)
    print(
        json.dumps(
            {k: report[k] for k in ("status", "upserted_points", "verified_points")},
            ensure_ascii=False,
        )
    )
    return code


# ---------------------------------------------------------------------------
# 6. CLI: 서버 주소와 Collection을 선택하며 기존 Collection 삭제 옵션은 두지 않습니다.
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """기본은 로컬 Qdrant이며 API 키가 필요한 서버는 환경변수로 전달합니다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=Path, default=ARTIFACTS / "chunks.jsonl")
    parser.add_argument(
        "--embeddings", type=Path, default=ARTIFACTS / "embeddings.jsonl"
    )
    parser.add_argument(
        "--embedding-report",
        type=Path,
        help="기본값: 임베딩 파일과 같은 폴더의 embedding-report.json",
    )
    parser.add_argument(
        "--report", type=Path, default=ARTIFACTS / "indexing-report.json"
    )
    parser.add_argument(
        "--url", default=os.environ.get("QDRANT_URL", "http://localhost:6333")
    )
    parser.add_argument("--collection", default="glance_text_v1")
    parser.add_argument("--with-bm25", action="store_true",
                        help="공통 Kiwi 규칙으로 검색용 payload와 Qdrant 1.20 BM25 인덱스를 함께 준비합니다.")
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="로컬 보고서 덮어쓰기만 허용; Collection 삭제 아님",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Qdrant 연결·파일 저장 없이 입력·point 생성 검증",
    )
    parser.add_argument("--no-progress", action="store_true", help="tqdm 표시 생략")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"색인 실패: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
