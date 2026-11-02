# /// script
# requires-python = ">=3.11"
# dependencies = ["tqdm==4.67.3", "tiktoken==0.13.0"]
# ///
"""
정제 문서를 문서별 청크로 나누고 실제 토크나이저로 임베딩 입력 길이를 검사합니다.

text-embedding-3-small의 cl100k_base 인코딩으로 토큰 수를 로컬에서 계산합니다.
첫 인코딩 로드에는 tiktoken의 인코딩 데이터 다운로드·캐시가 필요할 수 있습니다.
모델 가중치 다운로드, 임베딩 API 호출, Qdrant 적재, 작품 ID 매핑은 수행하지 않습니다.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from tqdm import tqdm

# ---------------------------------------------------------------------------
# 1. 공통 처리와 설정: 전처리의 JSON 검증·해시·안전한 저장 함수만 재사용합니다.
# ---------------------------------------------------------------------------
SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[2]
PREPROCESSING_SCRIPT = SCRIPT.with_name("rag-preprocessing.py")
CHUNKING_VERSION = "rag-chunking-v2"
TEMPLATE_VERSION = "gta-embedding-context-v1"
EMBEDDING_MODEL = "text-embedding-3-small"
MODEL_MAX_TOKENS = 8192
ENCODING_NAME = "cl100k_base"


def load_preprocessing_helpers():
    """하이픈 파일을 모듈로 읽습니다. 전처리 main이나 원본 데이터 처리는 실행하지 않습니다."""
    spec = importlib.util.spec_from_file_location(
        "gta_chunking_preprocessing", PREPROCESSING_SCRIPT
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("같은 디렉토리에 rag-preprocessing.py가 필요합니다.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preprocessing = load_preprocessing_helpers()
require = preprocessing.require
sha256 = preprocessing.sha256


@dataclass(frozen=True)
class ChunkSettings:
    """길이는 최종 embedding_text의 토큰 수이며 overlap만 본문 토큰 수 기준입니다."""

    embedding_model: str = EMBEDDING_MODEL
    model_max_tokens: int = MODEL_MAX_TOKENS
    target_tokens: int = 384
    max_tokens: int = 512
    overlap_tokens: int = 64
    document_prefix: str = ""
    embedding_model_version: str | None = None

    def validate(self) -> None:
        """실험 설정과 사용자가 지정한 모델 한도를 구분하고 잘못된 조합을 거부합니다."""
        require(
            self.embedding_model == EMBEDDING_MODEL,
            f"현재 지원하는 임베딩 모델은 {EMBEDDING_MODEL}입니다.",
        )
        values = (
            self.overlap_tokens,
            self.target_tokens,
            self.max_tokens,
            self.model_max_tokens,
        )
        require(
            all(type(value) is int for value in values), "토큰 설정은 정수여야 합니다."
        )
        require(
            0
            <= self.overlap_tokens
            < self.target_tokens
            <= self.max_tokens
            <= self.model_max_tokens
            <= MODEL_MAX_TOKENS,
            "0 <= overlap_tokens < target_tokens <= max_tokens <= model_max_tokens <= 8192여야 합니다.",
        )


class TokenCounter(Protocol):
    """테스트 대역과 실제 토크나이저를 같은 경계로 사용합니다."""

    identity: dict

    def count(self, text: str) -> int:
        """문자 수가 아닌 실제 토큰 개수를 반환합니다."""
        ...


class TiktokenCounter:
    """OpenAI 임베딩 입력 문자열을 cl100k_base로 계산하며 API를 호출하지 않습니다."""

    def __init__(self):
        import tiktoken

        try:
            self.encoding = tiktoken.get_encoding(ENCODING_NAME)
        except Exception as error:
            raise ValueError(
                f"{ENCODING_NAME} 인코딩을 준비하지 못했습니다: {error}"
            ) from error
        self.identity = {
            "backend": "tiktoken",
            "backend_version": tiktoken.__version__,
            "encoding_name": self.encoding.name,
            "special_token_policy": "ordinary_text; no added special tokens",
        }

    def count(self, text: str) -> int:
        """BOS/EOS 등을 추가하지 않으며 special token 모양의 문자열도 일반 본문으로 셉니다."""
        try:
            return len(self.encoding.encode_ordinary(text))
        except Exception as error:
            raise ValueError(f"토큰화에 실패했습니다: {error}") from error


# ---------------------------------------------------------------------------
# 2. 입력 검증: 보류 문서도 집계하되 completed + indexable=true만 청킹합니다.
# ---------------------------------------------------------------------------
def is_eligible(doc: dict) -> bool:
    """정보성 quality_flags나 미설정 E2E 상태로 문서를 제외하지 않습니다."""
    provenance = doc["provenance"]
    return (
        provenance["preprocessing_status"] == "completed"
        and provenance["indexable"] is True
    )


def validate_input(doc: object) -> None:
    """정제 결과의 현재 해시를 엄격히 검사합니다. 이 단계에서는 해시 차이를 보정하지 않습니다."""
    require(isinstance(doc, dict), "문서는 JSON 객체여야 합니다.")
    require(
        doc.get("schema_version") == "gta-document-v1",
        "지원하지 않는 문서 스키마입니다.",
    )
    require(
        doc.get("doc_type") in ("exhibit", "background"),
        "doc_type이 유효하지 않습니다.",
    )
    for key in ("doc_id", "title"):
        preprocessing.string(doc.get(key), key)
    # 전처리 후 빈 본문으로 보류된 문서는 검증 오류 대신 skipped로 기록합니다.
    preprocessing.string(doc.get("text"), "text", empty=True)
    require(isinstance(doc.get("metadata"), dict), "metadata 객체가 필요합니다.")
    provenance = doc.get("provenance")
    require(isinstance(provenance, dict), "provenance 객체가 필요합니다.")
    require(
        provenance.get("preprocessing_status") in ("pending", "completed"),
        "전처리 상태가 유효하지 않습니다.",
    )
    require(
        "indexable" in provenance
        and (provenance["indexable"] is None or type(provenance["indexable"]) is bool),
        "indexable은 boolean 또는 null이어야 합니다.",
    )
    require("preprocess_version" in provenance, "preprocess_version 필드가 없습니다.")
    preprocessing.string(
        provenance["preprocess_version"], "preprocess_version", nullable=True
    )
    if provenance["preprocessing_status"] == "pending":
        require(
            provenance["indexable"] is None,
            "pending 문서의 indexable은 null이어야 합니다.",
        )
    else:
        require(
            type(provenance["indexable"]) is bool
            and provenance["preprocess_version"] is not None,
            "completed 문서에는 indexable과 preprocess_version이 필요합니다.",
        )
    require(
        provenance.get("text_hash") == sha256(doc["text"]),
        "text_hash가 현재 정제 본문과 다릅니다.",
    )
    if is_eligible(doc):
        preprocessing.validate_document(doc)


def read_documents(
    raw: bytes, *, progress: bool
) -> tuple[list[tuple[int, dict]], list[dict]]:
    """입력 오류를 행 번호로 기록하며 잘못된 행을 제외한 부분 색인을 만들지 않습니다."""
    records, errors, seen = [], [], {}
    lines = raw.splitlines()
    if not lines:
        errors.append({"line": 0, "error": "입력 파일이 비어 있습니다."})
    for line_number, line in enumerate(
        tqdm(lines, desc="청킹 입력 검증", unit="문서", disable=not progress), 1
    ):
        doc = None
        try:
            require(bool(line.strip()), "빈 JSONL 행입니다.")
            doc = preprocessing.strict_json(line.decode("utf-8"))
            validate_input(doc)
            require(
                doc["doc_id"] not in seen,
                f"중복 doc_id입니다. 첫 행: {seen.get(doc['doc_id'])}",
            )
            seen[doc["doc_id"]] = line_number
            records.append((line_number, doc))
        except (ValueError, UnicodeError) as error:
            errors.append(
                {
                    "line": line_number,
                    "doc_id": doc.get("doc_id") if isinstance(doc, dict) else None,
                    "error": str(error),
                }
            )
    return records, errors


# ---------------------------------------------------------------------------
# 3. 문맥 구성: 제공된 제목·한정어·속성만 사용하며 새 사실이나 절 제목을 생성하지 않습니다.
# ---------------------------------------------------------------------------
def build_context(
    doc: dict, counter: TokenCounter, settings: ChunkSettings
) -> tuple[str, list[dict], list[str]]:
    """긴 선택 속성은 생략 내역을 남기고 줄이되 필수 제목·한정어는 조용히 자르지 않습니다."""
    title = " ".join(doc["title"].split())
    qualifier = doc["metadata"]["qualifier"].strip()
    title_fields = ["title"]
    if qualifier and f"({qualifier})" not in title:
        title += f" ({qualifier})"
        title_fields.append("metadata.qualifier")
    label = "전시품" if doc["doc_type"] == "exhibit" else "주제"
    lines = [(f"{label}: {title}", title_fields, True)]
    if doc["doc_type"] == "exhibit":
        for key in ("국적/시대", "재질"):
            value = doc["metadata"]["attributes"].get(key, "").strip()
            if value:
                lines.append(
                    (
                        f"{key}: {' '.join(value.split())}",
                        [f"metadata.attributes.{key}"],
                        False,
                    )
                )
        description = (
            "소장품 추가 설명"
            if doc["doc_id"].endswith(":collection_description")
            else "상설전시 설명"
        )
        lines.append((f"설명 구분: {description}", ["doc_id"], False))
    else:
        lines.append(("설명 구분: 배경 지식", ["doc_type"], False))
    omitted = []
    while True:
        context = (
            settings.document_prefix
            + "\n".join(value for value, _, _ in lines)
            + "\n\n"
        )
        # 본문 한 글자까지 넣을 수 있는지 확인하고, 실제 청크는 다시 전체 토큰 수를 검사합니다.
        if counter.count(context + doc["text"][:1]) <= settings.max_tokens:
            refs = [
                {"doc_id": doc["doc_id"], "field": field}
                for _, fields, _ in lines
                for field in fields
            ]
            return context, refs, omitted
        optional = next(
            (index for index in range(len(lines) - 1, -1, -1) if not lines[index][2]),
            None,
        )
        require(
            optional is not None,
            "필수 제목·문맥과 본문 한 글자가 토큰 예산을 초과합니다. 설정 또는 제목을 검토하세요.",
        )
        _, fields, _ = lines.pop(optional)
        omitted.extend(fields)


# ---------------------------------------------------------------------------
# 4. 문서별 분할: 원문 substring과 위치를 보존하고 문단·문장·공백 경계를 우선합니다.
# ---------------------------------------------------------------------------
def text_boundaries(text: str) -> list[list[int]]:
    """경계 뒤 공백까지 앞 청크에 포함해 본문 중간 문자가 유실되지 않도록 합니다."""
    patterns = (r"\n[ \t]*\n+", r"[.!?。！？…]+[\"'”’」』)]*\s+", r"\s+")
    return [
        [match.end() for match in re.finditer(pattern, text)] for pattern in patterns
    ]


def fitting_end(
    text: str,
    start: int,
    context: str,
    budget: int,
    counter: TokenCounter,
    settings: ChunkSettings,
) -> int | None:
    """실제 토큰 수로 검사한 접두 구간을 찾습니다. 토큰을 decode해 본문을 재작성하지 않습니다."""
    low, high, best = start + 1, len(text), None
    # BPE 경계에서 길이가 비단조적일 수 있어 최대 길이를 보장하지는 않습니다.
    # 반환하는 후보 자체는 검사된 구간이며, 선택한 최종 문장 경계도 별도로 검사합니다.
    while low <= high:
        middle = (low + high) // 2
        if counter.count(context + text[start:middle]) <= budget:
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    return best


def choose_end(
    text: str,
    start: int,
    covered: int,
    context: str,
    boundaries: list[list[int]],
    counter: TokenCounter,
    settings: ChunkSettings,
) -> int | None:
    """남은 본문이 한도 안이면 하나로 유지하고, 길면 target 근처의 의미 경계를 선택합니다."""
    if counter.count(context + text[start:]) <= settings.max_tokens:
        return len(text)
    hard_end = fitting_end(text, start, context, settings.max_tokens, counter, settings)
    if hard_end is None or hard_end <= covered:
        return None
    target_end = (
        fitting_end(text, start, context, settings.target_tokens, counter, settings)
        or hard_end
    )
    for group in boundaries:
        before = [end for end in group if covered < end <= min(target_end, hard_end)]
        after = [end for end in group if max(covered, target_end) < end <= hard_end]
        for end in [*reversed(before), *after]:
            if (
                text[start:end].strip()
                and counter.count(context + text[start:end]) <= settings.max_tokens
            ):
                return end
    return target_end if target_end > covered else hard_end


def overlap_start(
    text: str,
    start: int,
    end: int,
    boundaries: list[list[int]],
    counter: TokenCounter,
    budget: int,
) -> int:
    """겹침은 본문 토큰 상한 안에서 정하며 이전 시작점보다 반드시 앞으로 이동합니다."""
    if budget == 0:
        return end
    low, high, best = start + 1, end, end
    while low <= high:
        middle = (low + high) // 2
        if counter.count(text[middle:end]) <= budget:
            best = middle
            high = middle - 1
        else:
            low = middle + 1
    for group in boundaries:
        for candidate in group:
            if best <= candidate < end and counter.count(text[candidate:end]) <= budget:
                return candidate
    return best


def split_spans(
    text: str, context: str, counter: TokenCounter, settings: ChunkSettings
) -> list[tuple[int, int]]:
    """본문 전체를 덮는 범위를 만들며 overlap 때문에 진행이 멈추면 그 겹침을 제거합니다."""
    boundaries = text_boundaries(text)
    spans = []
    start, covered = 0, 0
    while covered < len(text):
        end = choose_end(text, start, covered, context, boundaries, counter, settings)
        if end is None and start < covered:
            start = covered
            end = choose_end(
                text, start, covered, context, boundaries, counter, settings
            )
        require(
            end is not None and end > covered,
            "본문을 토큰 한도 내에서 앞으로 분할할 수 없습니다.",
        )
        require(
            bool(text[start:end].strip()),
            "본문 없이 공백만 포함하는 청크가 생성됐습니다.",
        )
        require(
            counter.count(context + text[start:end]) <= settings.max_tokens,
            "최종 청크가 토큰 한도를 초과했습니다.",
        )
        spans.append((start, end))
        covered = end
        if end < len(text):
            start = overlap_start(
                text, start, end, boundaries, counter, settings.overlap_tokens
            )
    return spans


# ---------------------------------------------------------------------------
# 5. 청크 생성: 부모 해시·원본 이력을 보존하고 본문/임베딩 입력 해시를 각각 기록합니다.
# ---------------------------------------------------------------------------
def chunk_document(
    doc: dict, counter: TokenCounter, settings: ChunkSettings
) -> tuple[list[dict], list[str]]:
    """동일 문서·설정에서 재현 가능한 청크를 생성합니다. 시연 설정은 ID 재료에서 제외합니다."""
    settings.validate()
    require(is_eligible(doc), "정제 완료·인덱싱 대상 문서만 청킹할 수 있습니다.")
    context, refs, omitted = build_context(doc, counter, settings)
    spans = split_spans(doc["text"], context, counter, settings)
    chunks = []
    configuration = {
        **asdict(settings),
        "tokenizer": counter.identity,
        "chunking_version": CHUNKING_VERSION,
        "embedding_template_version": TEMPLATE_VERSION,
    }
    for index, (start, end) in enumerate(spans):
        text = doc["text"][start:end]
        embedding_text = context + text
        provenance = deepcopy(doc["provenance"])
        for ref in refs:
            if ref not in provenance["context_refs"]:
                provenance["context_refs"].append(deepcopy(ref))
        identity = {
            "parent_doc_id": doc["doc_id"],
            "parent_text_hash": doc["provenance"]["text_hash"],
            "chunk_index": index,
            "start_char": start,
            "end_char": end,
            "text_hash": sha256(text),
            "embedding_text_hash": sha256(embedding_text),
            "settings": configuration,
        }
        chunk_id = "chunk:" + sha256(
            json.dumps(
                identity,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        chunks.append(
            {
                "schema_version": "gta-chunk-v1",
                "chunk_id": chunk_id,
                "parent_doc_id": doc["doc_id"],
                "chunk_index": index,
                "doc_type": doc["doc_type"],
                "title": doc["title"],
                "section_title": None,
                "start_char": start,
                "end_char": end,
                "text": text,
                "embedding_text": embedding_text,
                "metadata": deepcopy(doc["metadata"]),
                "provenance": provenance,
                "text_hash": sha256(text),
                "embedding_text_hash": sha256(embedding_text),
                "embedding_token_count": counter.count(embedding_text),
                "chunking_version": CHUNKING_VERSION,
                "embedding_template_version": TEMPLATE_VERSION,
            }
        )
    validate_chunks(doc, chunks, counter, settings)
    return chunks, omitted


def validate_chunks(
    doc: dict, chunks: list[dict], counter: TokenCounter, settings: ChunkSettings
) -> None:
    """본문 범위·겹침·최종 토큰 수·해시를 검사해 누락이나 잘림을 정상 결과로 내보내지 않습니다."""
    require(bool(chunks), "대상 문서에 청크가 없습니다.")
    previous_start, covered = -1, 0
    identifiers = set()
    for index, chunk in enumerate(chunks):
        start, end = chunk["start_char"], chunk["end_char"]
        require(
            previous_start < start <= covered < end <= len(doc["text"]),
            "청크 범위에 누락·역순·진행 정체가 있습니다.",
        )
        require(
            chunk["chunk_index"] == index and chunk["parent_doc_id"] == doc["doc_id"],
            "청크의 부모·순번이 다릅니다.",
        )
        require(
            chunk["text"] == doc["text"][start:end],
            "청크 본문이 정제 원문의 해당 구간과 다릅니다.",
        )
        count = counter.count(chunk["embedding_text"])
        require(
            count == chunk["embedding_token_count"]
            and 0 < count <= settings.max_tokens,
            "최종 임베딩 입력의 토큰 수가 잘못됐습니다.",
        )
        require(
            counter.count(doc["text"][start:covered]) <= settings.overlap_tokens,
            "본문 겹침이 설정한 토큰 상한을 초과합니다.",
        )
        require(
            chunk["text_hash"] == sha256(chunk["text"])
            and chunk["embedding_text_hash"] == sha256(chunk["embedding_text"]),
            "청크 해시가 본문과 다릅니다.",
        )
        require(
            chunk["provenance"]["text_hash"] == doc["provenance"]["text_hash"],
            "부모 문서 해시가 변경됐습니다.",
        )
        require(chunk["chunk_id"] not in identifiers, "청크 ID가 중복됐습니다.")
        identifiers.add(chunk["chunk_id"])
        previous_start, covered = start, end
    require(covered == len(doc["text"]), "문서 끝부분이 청크에 포함되지 않았습니다.")


# ---------------------------------------------------------------------------
# 6. 실행과 보고서: 오류가 하나라도 있으면 부분 청크 파일을 게시하지 않습니다.
# ---------------------------------------------------------------------------
def render_json(value: object) -> str:
    """보고서에 비표준 숫자를 쓰지 않고 한국어와 실제 줄바꿈을 보존합니다."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def run(args: argparse.Namespace, *, counter: TokenCounter | None = None) -> int:
    """원본을 보호하며 모든 문서의 처리·제외·실패를 보고합니다. counter 주입은 테스트용입니다."""
    settings = ChunkSettings(
        embedding_model=args.embedding_model,
        embedding_model_version=args.embedding_model_version,
        model_max_tokens=args.model_max_tokens,
        target_tokens=args.target_tokens,
        max_tokens=args.max_tokens,
        overlap_tokens=args.overlap_tokens,
        document_prefix=args.document_prefix,
    )
    settings.validate()
    protected = {
        args.input.resolve(),
        SCRIPT,
        PREPROCESSING_SCRIPT,
    }
    destinations = [args.output.resolve(), args.report.resolve()]
    require(
        len(set(destinations)) == 2 and not protected.intersection(destinations),
        "입력·코드·출력·보고서 경로가 겹칩니다.",
    )
    require(
        not any(path.is_relative_to(ROOT / "data/raw") for path in destinations),
        "data/raw 아래에는 결과를 저장하지 않습니다.",
    )
    if not args.dry_run and not args.overwrite:
        for path in destinations:
            require(
                not path.exists(),
                f"파일이 이미 있습니다: {path}; 다른 경로나 --overwrite를 사용하세요.",
            )

    raw = args.input.read_bytes()
    records, errors = read_documents(raw, progress=not args.no_progress)
    report = {
        "chunking_version": CHUNKING_VERSION,
        "embedding_template_version": TEMPLATE_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": {
            "path": str(args.input.resolve()),
            "sha256": sha256(raw),
            "line_count": len(raw.splitlines()),
        },
        "settings": asdict(settings),
        "errors": errors,
        "documents": [],
    }
    if not errors:
        eligible_count = sum(is_eligible(doc) for _, doc in records)
        if eligible_count == 0:
            errors.append(
                {
                    "line": None,
                    "error": "completed이면서 indexable=true인 문서가 없습니다.",
                }
            )
        elif counter is None:
            try:
                counter = TiktokenCounter()
            except (OSError, ValueError, ImportError) as error:
                errors.append({"line": None, "error": f"토크나이저 설정: {error}"})
    if counter is not None:
        report["tokenizer"] = dict(counter.identity)

    chunks = []
    if not errors:
        for line, doc in tqdm(
            records, desc="문서별 청킹·토큰 검증", unit="문서", disable=args.no_progress
        ):
            entry = {
                "line": line,
                "doc_id": doc["doc_id"],
                "parent_text_hash": doc["provenance"]["text_hash"],
            }
            if not is_eligible(doc):
                entry.update(
                    status="skipped",
                    preprocessing_status=doc["provenance"]["preprocessing_status"],
                    indexable=doc["provenance"]["indexable"],
                    chunk_count=0,
                )
            else:
                try:
                    document_chunks, omitted = chunk_document(doc, counter, settings)
                    chunks.extend(document_chunks)
                    entry.update(
                        status="chunked",
                        chunk_count=len(document_chunks),
                        omitted_context_fields=omitted,
                    )
                except (ValueError, RuntimeError) as error:
                    entry.update(status="failed", error=str(error), chunk_count=0)
                    errors.append(
                        {"line": line, "doc_id": doc["doc_id"], "error": str(error)}
                    )
            report["documents"].append(entry)

    if errors:
        report["status"] = "failed"
        if not args.dry_run:
            preprocessing.write_outputs(
                [(args.report, render_json(report))], overwrite=args.overwrite
            )
        for error in errors:
            print(f"청킹 오류 (행 {error['line']}): {error['error']}", file=sys.stderr)
        return 2

    require(
        len({chunk["chunk_id"] for chunk in chunks}) == len(chunks),
        "전체 청크 ID에 중복이 있습니다.",
    )
    token_counts = sorted(chunk["embedding_token_count"] for chunk in chunks)
    output = "".join(
        json.dumps(chunk, ensure_ascii=False, allow_nan=False) + "\n"
        for chunk in chunks
    )
    report.update(
        status="completed",
        summary={
            "input_documents": len(records),
            "chunked_documents": sum(
                entry["status"] == "chunked" for entry in report["documents"]
            ),
            "skipped_documents": sum(
                entry["status"] == "skipped" for entry in report["documents"]
            ),
            "chunks": len(chunks),
        },
        token_distribution={
            "min": token_counts[0],
            "median": token_counts[len(token_counts) // 2],
            "max": token_counts[-1],
            "total": sum(token_counts),
        },
        chunk_doc_types=dict(Counter(chunk["doc_type"] for chunk in chunks)),
        output={"path": str(args.output.resolve()), "sha256": sha256(output)},
    )
    if not args.dry_run:
        preprocessing.write_outputs(
            [(args.output, output), (args.report, render_json(report))],
            overwrite=args.overwrite,
        )
    print(
        json.dumps({"dry_run": args.dry_run, **report["summary"]}, ensure_ascii=False)
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """text-embedding-3-small 기본값으로 실행하며 프로젝트 청킹 예산을 조정할 수 있습니다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        type=Path,
        default=ROOT / "data/artifacts/knowledge-index/documents.preprocessed.jsonl",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "data/artifacts/knowledge-index/chunks.jsonl",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "data/artifacts/knowledge-index/chunking-report.json",
    )
    parser.add_argument(
        "--embedding-model",
        default=EMBEDDING_MODEL,
        choices=[EMBEDDING_MODEL],
        help="실제 임베딩에 사용할 모델 식별자",
    )
    parser.add_argument(
        "--embedding-model-version", help="모델의 버전 또는 revision; 확정한 값을 기록"
    )
    parser.add_argument(
        "--model-max-tokens",
        type=int,
        default=MODEL_MAX_TOKENS,
        help="운영 입력 한도; 모델의 최대 8192토큰 이하로만 설정",
    )
    parser.add_argument("--target-tokens", type=int, default=384)
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--overlap-tokens", type=int, default=64)
    parser.add_argument(
        "--document-prefix",
        default="",
        help="선택적인 문서 접두어; 기본은 빈 문자열이며 최종 토큰 예산에 포함",
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="기존 청크·보고서 덮어쓰기 허용"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="파일 저장 없이 청킹과 길이 검사"
    )
    parser.add_argument("--no-progress", action="store_true", help="tqdm 표시 생략")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"청킹 실패: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
