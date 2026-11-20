# /// script
# requires-python = ">=3.11"
# dependencies = ["tqdm==4.67.3"]
# ///
"""documents.jsonl을 검증·정제하고, 보류 문서를 포함한 결과와 처리 보고서를 저장합니다.

실행 예: uv run --script pipelines/knowledge-index/rag-preprocessing.py
작품 ID 매핑·청킹·임베딩·Qdrant 적재는 후속 단계에서 수행합니다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import unicodedata
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from tqdm import tqdm

# ---------------------------------------------------------------------------
# 1. 경로와 규칙 버전: 원본·생성 이력은 유지하고 정제 결과만 별도로 저장합니다.
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[2]
PREPROCESS_VERSION = "rag-preprocessing-v3"
SCHEMA_VERSION = "gta-document-v1"
HASH_PATTERN = re.compile(r"[0-9a-fA-F]{64}\Z")

# 사용자 확인(2026-11-01): 이미 수정된 본문을 역치환해 기존 해시를 확인합니다.
# 이 규칙은 연도를 자동 교정하거나 다른 본문 변경을 무조건 허용하지 않습니다.
CONFIRMED_INPUT_CORRECTIONS = {
    "background:6e0633e2b79b8c3d5463fc8bafda75ab635ffb88a3cc93c7941abfdf2b01687a": (
        "1322년(공민왕 22)",
        "1373년(공민왕 22)",
    ),
}

# 확인된 개별 치환은 주변 단어의 띄어쓰기까지 보존하므로 일반 규칙보다 먼저 적용합니다.
FOOTNOTE_REPLACEMENTS = {
    "background:6e0633e2b79b8c3d5463fc8bafda75ab635ffb88a3cc93c7941abfdf2b01687a": (
        "절본주12형태",
        "절본 형태",
    ),
    "background:47c210b4d55e908157706d9fd79594d300dcd3698b357e57e6709c4c0b82ebd0": (
        "관음보살주1은",
        "관음보살은",
    ),
    "background:0d07762bc67076e4947cf877b0461746f0b07a8f829543b44c5b21ebffb35eaf": (
        "급제주1해",
        "급제해",
    ),
    "background:558bce1d2b57d6fa164b6b44049a674382414afc838c8bcc7740e2c611d52e3f": (
        "되고주1,",
        "되고,",
    ),
}

# 출처별 표기가 확인된 경우만 제거합니다. "주1회", "주2일" 같은 빈도와
# 연도·수량은 보존하고, 다른 출처의 주숫자 표기는 기존처럼 검토 대상으로 둡니다.
KOREAN_FOOTNOTE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])주[0-9]+"
    r"(?![0-9]|[ \t]*(?:회|일|시간|분|초|개월|년|차))"
)
# Wikipedia 인용 뒤의 얇은 공백으로 연결된 쪽수도 함께 정리합니다([1]:\u200a102).
# 일반 콜론 뒤 숫자, [1, 2], [그림 1], [[1]] 등은 이 규칙으로 제거하지 않습니다.
NUMERIC_CITATION_PATTERN = re.compile(
    r"(?<!\[)\[[0-9]+\](?!\])"
    r"(?::[\u2009\u200a\u202f]+[0-9]+(?:[-–][0-9]+)?"
    r"(?![0-9A-Za-z가-힣])[\u2009\u200a\u202f]*)?"
)

# 사용자 결정: 지도 두 문서는 출처·본문을 유지해 E2E 실험에 포함합니다.
# 아래 차이는 정보성 quality_flags와 보고서에 남기며 단독 보류 사유로 쓰지 않습니다.
MAP_REVIEW_RULES = {
    "exhibit:759_29242:description": (
        "22첩",
        "map_volume_review",
        "연결 소장품의 23첩 서술과 범위·수치 확인이 필요합니다.",
    ),
    "exhibit:759_29242:collection_description": (
        "완도",
        "map_scope_review",
        "전시 설명의 의주·위화도와 소장품 설명의 지리적 범위가 다릅니다.",
    ),
}


def sha256(data: str | bytes) -> str:
    """문자열은 UTF-8로 인코딩해 문서와 실행 입력의 SHA-256을 계산합니다."""
    return hashlib.sha256(
        data.encode("utf-8") if isinstance(data, str) else data
    ).hexdigest()


# ---------------------------------------------------------------------------
# 2. 입력 검증: 잘못된 행·중복 ID·해시 오류가 있으면 부분 결과를 만들지 않습니다.
# ---------------------------------------------------------------------------
def require(condition: bool, message: str) -> None:
    """
    입력 오류를 행 번호와 함께 수집할 수 있도록 일관된 예외로 알립니다.
    """
    if not condition:
        raise ValueError(message)


def string(
    value: object, field: str, *, empty: bool = False, nullable: bool = False
) -> None:
    """
    문자열의 타입과 공백 여부를 검사하며 명시적으로 허용한 null만 받습니다.
    """
    if nullable and value is None:
        return
    require(isinstance(value, str), f"{field}: 문자열이 필요합니다.")
    require(empty or bool(value.strip()), f"{field}: 빈 문자열은 허용하지 않습니다.")


def string_list(value: object, field: str, *, nonempty: bool = False) -> None:
    """
    식별자 배열의 타입·빈 값·중복을 검사하고 식별자의 원래 문자열을 유지합니다.
    """
    require(isinstance(value, list), f"{field}: 배열이 필요합니다.")
    require(not nonempty or bool(value), f"{field}: 빈 배열은 허용하지 않습니다.")
    for item in value:
        string(item, field)
    require(len(value) == len(set(value)), f"{field}: 중복 값이 있습니다.")


def strict_json(text: str) -> object:
    """
    JSON의 중복 키와 NaN/Infinity도 오류로 처리해 조용한 데이터 손실을 막습니다.
    """

    def object_pairs(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            require(key not in result, f"중복 JSON 키: {key}")
            result[key] = value
        return result

    def invalid_constant(value: str) -> None:
        raise ValueError(f"JSON에서 허용하지 않는 숫자: {value}")

    def finite_float(value: str) -> float:
        number = float(value)
        require(math.isfinite(number), f"유한 범위를 벗어난 JSON 숫자: {value}")
        return number

    return json.loads(
        text,
        object_pairs_hook=object_pairs,
        parse_constant=invalid_constant,
        parse_float=finite_float,
    )


def validate_document(doc: object) -> list[str]:
    """
    공통 스키마와 현재 본문 해시를 검사하고 확인된 수동 정정만 반환합니다.
    """
    require(isinstance(doc, dict), "문서는 JSON 객체여야 합니다.")
    require(
        doc.get("schema_version") == SCHEMA_VERSION,
        "지원하지 않는 schema_version입니다.",
    )
    require(
        doc.get("doc_type") in ("exhibit", "background"),
        "doc_type이 유효하지 않습니다.",
    )
    for key in ("doc_id", "title", "text"):
        string(doc.get(key), key)

    metadata, provenance = doc.get("metadata"), doc.get("provenance")
    require(isinstance(metadata, dict), "metadata: 객체가 필요합니다.")
    require(isinstance(provenance, dict), "provenance: 객체가 필요합니다.")
    for key in ("source", "text_language"):
        string(metadata.get(key), f"metadata.{key}")
    for key in ("source_url", "source_title", "source_language"):
        require(key in metadata, f"metadata.{key}: 필드가 없습니다.")
        string(metadata[key], f"metadata.{key}", nullable=True)
    if metadata["source_url"] is not None:
        url = urlsplit(metadata["source_url"])
        require(
            url.scheme in ("http", "https") and bool(url.netloc),
            "source_url이 유효하지 않습니다.",
        )
    require(
        metadata.get("content_kind")
        in (
            "museum_description",
            "user_provided_text",
            "source_based_korean_summary",
        ),
        "content_kind가 유효하지 않습니다.",
    )
    for key in ("record_ids", "entity_ids", "knowledge_ids", "e2e_record_ids"):
        string_list(metadata.get(key), f"metadata.{key}", nonempty=key == "record_ids")
    string(metadata.get("qualifier"), "metadata.qualifier", empty=True)
    require(
        isinstance(metadata.get("attributes"), dict), "attributes: 객체가 필요합니다."
    )
    for key, value in metadata["attributes"].items():
        string(value, f"attributes.{key}", empty=True)
    require(isinstance(metadata.get("rooms"), list), "rooms: 배열이 필요합니다.")
    for room in metadata["rooms"]:
        require(isinstance(room, dict), "rooms의 항목은 객체여야 합니다.")
        for key in ("gallery", "room"):
            string(room.get(key), f"rooms.{key}")

    # 원본의 record_id만 검증합니다. 런타임 artwork_id 생성·매핑은 하지 않습니다.
    if doc["doc_type"] == "exhibit":
        require(
            len(metadata["record_ids"]) == 1,
            "전시품 문서는 record_id 하나가 필요합니다.",
        )
        prefix = f"exhibit:{metadata['record_ids'][0]}:"
        require(
            doc["doc_id"]
            in (prefix + "description", prefix + "collection_description"),
            "전시품 doc_id와 record_ids가 다릅니다.",
        )
        require(
            not metadata["entity_ids"] and not metadata["knowledge_ids"],
            "전시품의 entity_ids/knowledge_ids는 빈 배열이어야 합니다.",
        )
    else:
        require(bool(metadata["entity_ids"]), "배경 문서의 entity_ids가 비어 있습니다.")
        require(
            doc["doc_id"].startswith("background:")
            and doc["doc_id"].removeprefix("background:") in metadata["knowledge_ids"],
            "배경 doc_id와 knowledge_ids가 다릅니다.",
        )
        require(not metadata["attributes"], "배경 문서에 전시품 속성을 넣지 않습니다.")

    status = metadata.get("e2e_selection_status")
    require(
        status in ("unconfigured", "configured"),
        "e2e_selection_status가 유효하지 않습니다.",
    )
    require("is_e2e_exhibit" in metadata, "is_e2e_exhibit 필드가 없습니다.")
    require(
        set(metadata["e2e_record_ids"]) <= set(metadata["record_ids"]),
        "e2e_record_ids가 관련 전시품 범위를 벗어났습니다.",
    )
    if status == "unconfigured":
        require(
            metadata["is_e2e_exhibit"] is None and not metadata["e2e_record_ids"],
            "미설정 E2E 상태는 null/빈 목록이어야 합니다.",
        )
    elif doc["doc_type"] == "background":
        require(
            metadata["is_e2e_exhibit"] is None,
            "배경 문서의 is_e2e_exhibit는 null이어야 합니다.",
        )
    else:
        require(
            type(metadata["is_e2e_exhibit"]) is bool
            and metadata["is_e2e_exhibit"] == bool(metadata["e2e_record_ids"]),
            "전시품 E2E 상태와 연결 목록이 다릅니다.",
        )

    for key in ("raw_text_hash", "text_hash"):
        require(
            isinstance(provenance.get(key), str)
            and HASH_PATTERN.fullmatch(provenance[key]) is not None,
            f"provenance.{key}: SHA-256이 필요합니다.",
        )
    string_list(provenance.get("quality_flags"), "provenance.quality_flags")
    require(
        isinstance(provenance.get("context_refs"), list)
        and all(isinstance(ref, dict) for ref in provenance["context_refs"]),
        "context_refs: 객체 배열이 필요합니다.",
    )
    for key in ("raw_refs", "images", "licenses", "collector_errors"):
        if key in provenance:
            require(
                isinstance(provenance[key], list)
                and all(isinstance(item, dict) for item in provenance[key]),
                f"provenance.{key}: 객체 배열이 필요합니다.",
            )
    if "input_file_sha256" in provenance:
        require(
            isinstance(provenance["input_file_sha256"], str)
            and HASH_PATTERN.fullmatch(provenance["input_file_sha256"]) is not None,
            "input_file_sha256이 유효하지 않습니다.",
        )
    processing = provenance.get("preprocessing_status")
    require(
        processing in ("pending", "completed"),
        "preprocessing_status가 유효하지 않습니다.",
    )
    require(
        "preprocess_version" in provenance and "indexable" in provenance,
        "전처리 상태 필드가 없습니다.",
    )
    string(provenance["preprocess_version"], "preprocess_version", nullable=True)
    if processing == "pending":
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

    # 현재 해시가 다르면 확인된 연도 변경만 역치환해 검증합니다. raw 해시는 유지합니다.
    actual_hash = sha256(doc["text"])
    if actual_hash == provenance["text_hash"].lower():
        return []
    correction = CONFIRMED_INPUT_CORRECTIONS.get(doc["doc_id"])
    if correction:
        before, after = correction
        if (
            doc["text"].count(after) == 1
            and sha256(doc["text"].replace(after, before, 1))
            == provenance["text_hash"].lower()
        ):
            return [
                f"사용자 확인 정정: {before} → {after}; 기존 본문 해시와의 차이를 기록함"
            ]
    raise ValueError(
        "text_hash가 실제 본문과 다릅니다. 확인되지 않은 본문 변경은 자동 승인하지 않습니다."
    )


def load_documents(
    raw: bytes, *, progress: bool
) -> tuple[list[tuple[int, dict, list[str]]], list[dict]]:
    """
    모든 행을 검증하고 오류를 모읍니다. 과거 수집 파일은 다시 읽지 않습니다.
    """
    records, errors, seen = [], [], {}
    lines = raw.splitlines()
    if not lines:
        errors.append({"line": 0, "error": "입력 파일이 비어 있습니다."})
    for number, line in enumerate(
        tqdm(lines, desc="입력 검증", unit="문서", disable=not progress), 1
    ):
        doc = None
        try:
            require(bool(line.strip()), "빈 JSONL 행입니다.")
            doc = strict_json(line.decode("utf-8"))
            corrections = validate_document(doc)
            require(
                doc["doc_id"] not in seen,
                f"중복 doc_id입니다. 첫 행: {seen.get(doc['doc_id'])}",
            )
            seen[doc["doc_id"]] = number
            records.append((number, doc, corrections))
        except (ValueError, UnicodeError) as error:
            errors.append(
                {
                    "line": number,
                    "doc_id": doc.get("doc_id") if isinstance(doc, dict) else None,
                    "error": str(error),
                }
            )
    known_ids = {
        identifier
        for _, doc, _ in records
        if doc["doc_type"] == "exhibit"
        for identifier in doc["metadata"]["record_ids"]
    }
    for number, doc, _ in records:
        unknown = set(doc["metadata"]["record_ids"]) - known_ids
        if unknown:
            errors.append(
                {
                    "line": number,
                    "doc_id": doc["doc_id"],
                    "error": f"입력에 없는 전시품 참조: {sorted(unknown)}",
                }
            )
    return records, errors


# ---------------------------------------------------------------------------
# 3. 본문 정제: 문단·고유명사·한자·단위·추정 표현을 보존하는 제한된 규칙입니다.
# ---------------------------------------------------------------------------
def clean_text(doc: dict) -> tuple[str, list[str]]:
    """
    본문만 정리하며 적용한 규칙 이름을 반환합니다. 제목과 메타데이터는 보존합니다.
    """
    text, changes = doc["text"], []
    source = doc["metadata"]["source"]
    replacement = FOOTNOTE_REPLACEMENTS.get(doc["doc_id"])
    transformations = (
        ("unicode_nfc", lambda value: unicodedata.normalize("NFC", value)),
        (
            "line_endings",
            lambda value: (
                value.replace("\r\n", "\n")
                .replace("\r", "\n")
                .replace("\u2028", "\n")
                .replace("\u2029", "\n\n")
            ),
        ),
        (
            "control_characters",
            lambda value: "".join(
                " "
                if unicodedata.category(char) == "Cc" and char not in "\n\t"
                else char
                for char in value
            ).replace("\ufeff", ""),
        ),
        (
            "confirmed_footnote_marker",
            lambda value: value.replace(*replacement) if replacement else value,
        ),
        (
            "korean_footnote_marker",
            lambda value: KOREAN_FOOTNOTE_PATTERN.sub("", value)
            if source == "한국민족문화대백과사전"
            else value,
        ),
        (
            "numeric_citation_marker",
            lambda value: NUMERIC_CITATION_PATTERN.sub("", value)
            if source == "Wikipedia"
            else value,
        ),
        (
            "whitespace",
            lambda value: re.sub(
                r"\n{3,}",
                "\n\n",
                "\n".join(
                    re.sub(r"[^\S\n]+", " ", line).strip() for line in value.split("\n")
                ),
            ).strip(),
        ),
    )
    for name, transform in transformations:
        cleaned = transform(text)
        if cleaned != text:
            changes.append(name)
            text = cleaned
    return text, changes


# ---------------------------------------------------------------------------
# 4. 품질 검토: 자동 확인 가능한 문제만 탐지하며 역사적 사실의 전수 검증은 아닙니다.
# ---------------------------------------------------------------------------
def review_content(
    doc: dict, text: str
) -> tuple[list[str], list[str], bool, list[str]]:
    """
    승인된 지도 차이는 기록만 남기고, 그 밖의 기존 보류와 새 문제는 유지합니다.
    """
    provenance = doc["provenance"]
    flags = list(provenance["quality_flags"])
    reasons = []
    notes = []
    map_rule = MAP_REVIEW_RULES.get(doc["doc_id"])
    # 이전 결과를 다시 입력해도 해당 문서의 승인된 지도 사유만 해제합니다.
    blocking_flags = [flag for flag in flags if not map_rule or flag != map_rule[1]]
    map_only_hold = bool(map_rule and flags and not blocking_flags)
    held = (provenance["indexable"] is False and not map_only_hold) or (
        bool(blocking_flags) and provenance["indexable"] is not True
    )
    if held:
        reasons.append("기존 보류 또는 미해결 quality_flags를 유지합니다.")

    checks = [
        (not text, "empty_after_cleaning", "정제 후 본문이 비었습니다."),
        (
            bool(KOREAN_FOOTNOTE_PATTERN.search(text)),
            "unreviewed_footnote",
            "확인된 제거 규칙에 없는 각주 후보가 남아 있습니다.",
        ),
        (
            bool(
                re.search(
                    r"</?(?:p|div|span|br|a|script|style|table|li)\b[^>]*>",
                    text,
                    re.IGNORECASE,
                )
            ),
            "html_review",
            "HTML 후보가 남아 있어 수동 검토가 필요합니다.",
        ),
        (
            bool(
                re.search(
                    r"(?m)^(?:목록으로|이전글|다음글|공유하기|인쇄하기)\s*$", text
                )
            ),
            "ui_review",
            "독립된 화면 조작 문구가 남아 있어 수동 검토가 필요합니다.",
        ),
        (
            bool(re.search(r"1322\s*년\s*\(공민왕\s*22\)", text)),
            "chronology_review",
            "확인된 연대 충돌이 남아 있습니다. 연도를 자동으로 교정하지 않습니다.",
        ),
    ]
    if map_rule:
        marker, code, reason = map_rule
        if marker in text or code in flags:
            if code not in flags:
                flags.append(code)
            notes.append(
                f"사용자 결정으로 E2E 실험에 포함하며 지도 차이는 보류하지 않습니다: {reason}"
            )
    for detected, code, reason in checks:
        if detected:
            if code not in flags:
                flags.append(code)
            reasons.append(reason)
            held = True
    return flags, reasons, held, notes


# ---------------------------------------------------------------------------
# 5. 선택적인 시연 대상 설정: 미지정이면 기존 unconfigured 상태를 그대로 둡니다.
# ---------------------------------------------------------------------------
def load_e2e_ids(
    path: Path | None, records: list[tuple[int, dict, list[str]]]
) -> set[str] | None:
    """
    명시적으로 전달한 JSON ID 배열만 검증하며 작품 ID 매핑은 수행하지 않습니다.
    """
    if path is None:
        return None
    ids = strict_json(path.read_text(encoding="utf-8"))
    string_list(ids, "E2E 전시품 ID 목록", nonempty=True)
    available = {
        identifier
        for _, doc, _ in records
        if doc["doc_type"] == "exhibit"
        for identifier in doc["metadata"]["record_ids"]
    }
    require(
        set(ids) <= available,
        f"알 수 없는 E2E 전시품 ID: {sorted(set(ids) - available)}",
    )
    return set(ids)


def preprocess_document(doc: dict, selected: set[str] | None) -> tuple[dict, dict]:
    """
    원본 사본에 정제 본문·해시·상태를 적용하고 모든 출처·수집 이력을 유지합니다.
    """
    result = deepcopy(doc)
    text, changes = clean_text(doc)
    flags, reasons, held, notes = review_content(doc, text)
    result["text"] = text
    result["provenance"].update(
        text_hash=sha256(text),
        preprocessing_status="completed",
        preprocess_version=PREPROCESS_VERSION,
        quality_flags=flags,
        indexable=not held,
    )
    if selected is not None:
        metadata = result["metadata"]
        metadata["e2e_selection_status"] = "configured"
        metadata["e2e_record_ids"] = [
            identifier
            for identifier in metadata["record_ids"]
            if identifier in selected
        ]
        metadata["is_e2e_exhibit"] = (
            bool(metadata["e2e_record_ids"])
            if result["doc_type"] == "exhibit"
            else None
        )
    entry = {
        "doc_id": doc["doc_id"],
        "changed": text != doc["text"],
        "changes": changes,
        "input_text_hash": sha256(doc["text"]),
        "stored_input_text_hash": doc["provenance"]["text_hash"],
        "output_text_hash": result["provenance"]["text_hash"],
        "indexable": not held,
        "quality_flags": flags,
        "hold_reasons": reasons,
        "review_notes": notes,
    }
    return result, entry


# ---------------------------------------------------------------------------
# 6. 출력과 CLI: 입력을 덮어쓰지 않으며 보류 문서도 결과 JSONL에 보존합니다.
# ---------------------------------------------------------------------------
def write_outputs(outputs: list[tuple[Path, str]], *, overwrite: bool) -> None:
    """
    모든 임시 파일을 먼저 완성한 뒤 각 파일을 게시하고 기본적으로 기존 파일을 보호합니다.
    """
    staged = []
    try:
        # 보고서 경로 문제도 실제 결과를 게시하기 전에 확인합니다.
        for path, content in outputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                staged.append((temporary, path))
                stream.write(content)
        for temporary, path in staged:
            if overwrite:
                os.replace(temporary, path)
            else:
                # link는 목적지가 이미 있으면 실패하므로 동시 실행에서도 덮어쓰지 않습니다.
                os.link(temporary, path)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> int:
    """
    입력 전체 검증 후 정제하며 실패 실행은 보고서와 종료 코드로 구분합니다.
    """
    inputs = {args.input.resolve()}
    if args.e2e_ids is not None:
        inputs.add(args.e2e_ids.resolve())
    destinations = [args.output.resolve(), args.report.resolve()]
    require(
        len(set(destinations)) == 2 and not inputs.intersection(destinations),
        "입력·출력·보고서 경로는 서로 달라야 합니다.",
    )
    if not args.dry_run and not args.overwrite:
        for path in destinations:
            require(
                not path.exists(),
                f"파일이 이미 있습니다: {path}; 다른 경로나 --overwrite를 사용하세요.",
            )

    raw = args.input.read_bytes()
    records, errors = load_documents(raw, progress=not args.no_progress)
    selected = None
    if not errors:
        try:
            selected = load_e2e_ids(args.e2e_ids, records)
        except (ValueError, OSError) as error:
            errors.append({"line": None, "error": f"E2E 설정: {error}"})
    report = {
        "preprocess_version": PREPROCESS_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input": {
            "path": str(args.input.resolve()),
            "sha256": sha256(raw),
            "line_count": len(raw.splitlines()),
        },
        "review_scope": "스키마·본문 해시·정제 규칙·알려진 내용 문제만 검사하며 외부 원문이나 역사적 사실을 전수 검증하지 않습니다.",
        "artwork_id_mapping": "deferred; metadata.record_ids를 보존함",
        "e2e_selection": sorted(selected) if selected is not None else None,
        "validation_errors": errors,
        "documents": [],
    }
    if errors:
        report["status"] = "validation_failed"
        if not args.dry_run:
            write_outputs(
                [
                    (
                        args.report,
                        json.dumps(
                            report, ensure_ascii=False, allow_nan=False, indent=2
                        )
                        + "\n",
                    )
                ],
                overwrite=args.overwrite,
            )
        for error in errors:
            print(f"검증 오류 (행 {error['line']}): {error['error']}", file=sys.stderr)
        return 2

    processed = []
    for number, doc, corrections in tqdm(
        records, desc="본문 정제·검토", unit="문서", disable=args.no_progress
    ):
        result, entry = preprocess_document(doc, selected)
        entry.update(line=number, accepted_input_corrections=corrections)
        processed.append(result)
        report["documents"].append(entry)
    output = "".join(
        json.dumps(doc, ensure_ascii=False, allow_nan=False) + "\n" for doc in processed
    )
    eligible = sum(doc["provenance"]["indexable"] for doc in processed)
    report.update(
        status="completed",
        summary={
            "documents": len(processed),
            "indexable": eligible,
            "held": len(processed) - eligible,
            "text_changed": sum(entry["changed"] for entry in report["documents"]),
            "accepted_input_corrections": sum(
                bool(entry["accepted_input_corrections"])
                for entry in report["documents"]
            ),
        },
        doc_types=dict(Counter(doc["doc_type"] for doc in processed)),
        e2e_statuses=dict(
            Counter(doc["metadata"]["e2e_selection_status"] for doc in processed)
        ),
        output={"path": str(args.output.resolve()), "sha256": sha256(output)},
    )
    if not args.dry_run:
        write_outputs(
            [
                (args.output, output),
                (
                    args.report,
                    json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
                    + "\n",
                ),
            ],
            overwrite=args.overwrite,
        )
    print(
        json.dumps({"dry_run": args.dry_run, **report["summary"]}, ensure_ascii=False)
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """실행 위치와 무관하게 저장소 기준 기본 경로를 사용하도록 인자를 구성합니다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        type=Path,
        default=ROOT / "data/raw/documents.jsonl",
        help="공통 문서 JSONL",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "data/artifacts/knowledge-index/documents.preprocessed.jsonl",
        help="보류 문서도 포함하는 정제 결과",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "data/artifacts/knowledge-index/preprocessing-report.json",
        help="검증 오류·변경·보류 기록",
    )
    parser.add_argument(
        "--e2e-ids", type=Path, help='선택적 JSON 배열 파일: ["759_9256", ...]'
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="기존 출력·보고서 덮어쓰기를 명시적으로 허용",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="파일 저장 없이 검증·정제 요약만 확인"
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="자동 검사 등에 사용할 때 tqdm 표시 생략",
    )
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError) as error:
        print(f"전처리 실패: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
