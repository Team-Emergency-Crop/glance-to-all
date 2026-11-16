"""
평가 시나리오와 정답 근거를 읽고 기준 KB와의 정합성을 검증합니다.

기대 답변과 정답 근거는 평가용 데이터이며 모델 요청에 포함하지 않습니다.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def digest(value: bytes | str) -> str:
    """
    바이트 또는 UTF-8로 인코딩한 문자열의 SHA-256을 16진수 문자열로 반환합니다.
    """
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def read_json(path: str | Path) -> dict:
    """
    UTF-8 JSON 파일을 읽으며 중복 필드와 NaN·Infinity 리터럴을 거절합니다.
    파일 읽기와 JSON 파싱 오류는 호출자에게 전파합니다.
    """
    def pairs(items):
        """
        같은 객체 안의 중복 필드를 거절하고 필드 목록을 딕셔너리로 만듭니다.
        """
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(value):
        """
        JSON 파서가 발견한 NaN·Infinity 상수를 허용하지 않고 오류를 냅니다.
        """
        raise ValueError(f"Invalid JSON number: {value}")

    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=pairs,
                      parse_constant=invalid)


def load_cases(path: str | Path) -> dict:
    """
    시나리오의 필드·근거·관련도·선행 순서·전제 검사 규칙을 검증합니다.
    원본 평가 파일의 해시를 sha256에 추가해 반환하며, 실제 KB 대조는 load_corpus에 맡깁니다.
    """
    data = read_json(path)

    version = data.get("schema_version")
    if version not in ("gta-evaluation-cases-v1", "gta-evaluation-cases-v2"):
        raise ValueError("Unsupported evaluation dataset")

    document_labels = version == "gta-evaluation-cases-v2"
    if document_labels and (data.get("annotation_unit") != "parent_document"
                            or data.get("references") != {}):
        raise ValueError("V2 needs parent-document labels and no chunk references")
    if document_labels:
        _validate_document_references(data.get("document_references"))
    
    cases, refs = data["cases"], data["references"]
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Empty or duplicate cases")
    
    by_id = {c["id"]: c for c in cases}
    for ref in refs.values():
        if not all(isinstance(ref.get(k), str) and ref[k] for k in
                   ("chunk_id", "parent_doc_id", "text_sha256")):
            
            raise ValueError("Invalid evidence reference")
        
    for case in cases:
        for key in ("id", "question", "artwork_id", "title", "answerability", "expected_behavior"):
            if not isinstance(case.get(key), str) or not case[key].strip():
                raise ValueError(f"Invalid case field: {key}")
            
        if type(case["retrieval_eligible"]) is not bool or type(case["all_evidence_eligible"]) is not bool:
            raise ValueError("Eligibility must be boolean")

        if document_labels and not isinstance(case.get("qrels"), dict):
            raise ValueError("Document qrels must be an object")
        
        for grade in case["qrels"].values():
            if type(grade) is not int or grade not in (1, 2):
                raise ValueError("Relevance grade must be 1 or 2")

        if document_labels:
            _validate_document_case(case)
            if not set(case["qrels"]).issubset(data["document_references"]):
                raise ValueError("Document relevance label has no reference metadata")
            # score_case also works independently of the dataset wrapper.
            case["annotation_unit"] = "parent_document"
            continue
            
        if case["retrieval_eligible"] != (2 in case["qrels"].values()):
            raise ValueError("Eligible case needs direct relevant documents")
        
        if case["all_evidence_eligible"] and (not case["retrieval_eligible"] or len(case["gold_groups"]) < 2):
            raise ValueError("All-Evidence needs multiple required facts")
        
        direct = set()
        for group in case["gold_groups"]:
            if not group["fact"] or not group["alternatives"]:
                raise ValueError("Empty evidence group")
            
            for alternative in group["alternatives"]:
                if not alternative or any(ref not in refs for ref in alternative):
                    raise ValueError("Unknown or empty evidence alternative")
                
                direct.update(refs[ref]["parent_doc_id"] for ref in alternative)

        if direct != {d for d, g in case["qrels"].items() if g == 2}:
            raise ValueError("Gold groups and direct qrels disagree")
        
        setup = case["setup"]
        if not setup or setup[0] != "intro" or len(set(setup)) != len(setup):
            raise ValueError("Setup must start with one intro")
        
        for step in setup[1:]:
            if step not in by_id or step == case["id"] or by_id[step]["artwork_id"] != case["artwork_id"]:
                raise ValueError("Invalid prerequisite")
            
            if by_id[step]["setup"] != setup[:setup.index(step)]:
                raise ValueError("Setup must contain prerequisites in order")
            
        condition = case.get("precondition")
        if condition and (condition["after"] not in setup or not condition["all_of_any"]
                          or any(not terms or any(not isinstance(t, str) or not t for t in terms)
                                 for terms in condition["all_of_any"])):
            raise ValueError("Invalid precondition gate")
        
    data["sha256"] = digest(Path(path).read_bytes())

    return data


def _validate_document_references(references: object) -> None:
    """원문 문서 메타데이터를 검증합니다. 청크 본문과 부모 문서 해시는 별개입니다."""
    if not isinstance(references, dict):
        raise ValueError("V2 needs document_references")
    for doc, ref in references.items():
        if (not isinstance(doc, str) or not doc.strip() or not isinstance(ref, dict)
                or not isinstance(ref.get("title"), str) or not ref["title"].strip()
                or ref.get("doc_type") not in ("exhibit", "background")):
            raise ValueError("Invalid document reference")
        text_hash = ref.get("text_sha256")
        if (not isinstance(text_hash, str) or len(text_hash) != 64
                or any(char not in "0123456789abcdef" for char in text_hash)):
            raise ValueError("Invalid parent document hash")
        records = ref.get("record_ids")
        if (not isinstance(records, list) or not records
                or any(not isinstance(record, str) or not record.strip() for record in records)
                or len(set(records)) != len(records)):
            raise ValueError("Invalid document record IDs")
        rooms = ref.get("rooms")
        if (not isinstance(rooms, list) or not rooms
                or any(not isinstance(room, dict)
                       or any(not isinstance(room.get(key), str) or not room[key].strip()
                              for key in ("gallery", "room")) for room in rooms)):
            raise ValueError("Invalid document rooms")


def _validate_document_case(case: dict) -> None:
    """문서 단위 AND/OR 라벨을 검증하며 청크 근거를 임의로 만들지 않습니다."""
    if case.get("annotation_unit", "parent_document") != "parent_document":
        raise ValueError("V2 case has an incompatible annotation unit")
    if case.get("gold_groups") != [] or case["all_evidence_eligible"]:
        raise ValueError("Document labels cannot claim chunk-level evidence coverage")
    if case.get("setup") != [] or case.get("precondition") is not None:
        raise ValueError("V2 cases must be independent, without setup or preconditions")

    answerability = case["answerability"]
    if answerability not in ("완전", "명시적 미상", "부분", "근거 없음", "명확화", "재표현"):
        raise ValueError("Unknown answerability")
    eligible = answerability in ("완전", "명시적 미상")
    if case["retrieval_eligible"] != eligible:
        raise ValueError("Only complete and explicitly unknown answers enter V2 ranking averages")

    qrels = case["qrels"]
    if any(not isinstance(doc, str) or not doc.strip() for doc in qrels):
        raise ValueError("Document IDs must be nonempty strings")
    direct = {doc for doc, grade in qrels.items() if grade == 2}
    if (eligible or answerability == "부분") and not direct:
        raise ValueError("Answerable facts need direct supporting documents")
    if answerability in ("근거 없음", "명확화", "재표현") and direct:
        raise ValueError("Nonfactual or unsupported questions cannot have direct document labels")

    groups = case.get("gold_document_groups")
    if not isinstance(groups, list):
        raise ValueError("V2 needs gold_document_groups")
    labeled = set()
    for group in groups:
        if (not isinstance(group, dict) or not isinstance(group.get("fact"), str)
                or not group["fact"].strip() or not isinstance(group.get("alternatives"), list)
                or not group["alternatives"]):
            raise ValueError("Invalid document evidence group")
        seen = set()
        for alternative in group["alternatives"]:
            if (not isinstance(alternative, list) or not alternative
                    or any(not isinstance(doc, str) or not doc.strip() for doc in alternative)
                    or len(set(alternative)) != len(alternative)):
                raise ValueError("Invalid document evidence alternative")
            key = frozenset(alternative)
            if key in seen:
                raise ValueError("Duplicate document evidence alternative")
            seen.add(key)
            labeled.update(alternative)
    if labeled != direct:
        raise ValueError("Document groups and direct qrels disagree")


def load_corpus(path: str | Path, dataset: dict) -> dict:
    """
    기준 청크 파일의 해시·개수·본문·작품 및 전시실 정보를 평가 데이터와 대조합니다.
    검증된 청크를 chunk_id로 조회하는 딕셔너리를 반환합니다. Qdrant에는 접속하지 않습니다.
    """
    raw = Path(path).read_bytes()
    if digest(raw) != dataset["corpus_sha256"]:
        raise ValueError("Corpus hash differs from evaluation labels")
    
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    corpus = {row["chunk_id"]: row for row in rows}

    if len(rows) != len(corpus) or len(rows) != dataset["corpus_count"]:
        raise ValueError("Corpus count or chunk IDs disagree")
    
    for ref in dataset["references"].values():
        row = corpus.get(ref["chunk_id"])
        if not row or row["parent_doc_id"] != ref["parent_doc_id"] or digest(row["text"]) != ref["text_sha256"]:
            raise ValueError("Evidence reference changed")
        
    by_parent = {}
    for row in rows:
        by_parent.setdefault(row["parent_doc_id"], []).append(row)
    parents = set(by_parent)
    if dataset.get("schema_version") == "gta-evaluation-cases-v2":
        for parent, ref in dataset["document_references"].items():
            if parent not in by_parent:
                raise ValueError("Document reference is absent from corpus")
            for row in by_parent[parent]:
                if (row["title"] != ref["title"] or row["doc_type"] != ref["doc_type"]
                        or row["metadata"]["record_ids"] != ref["record_ids"]
                        or row["metadata"]["rooms"] != ref["rooms"]
                        or row["provenance"]["text_hash"] != ref["text_sha256"]):
                    raise ValueError("Parent document metadata or source hash differs from corpus")
    for case in dataset["cases"]:
        if not set(case["qrels"]).issubset(parents):
            raise ValueError("Relevance label refers to an absent document")
        
        exhibit = [row for row in rows if row["doc_type"] == "exhibit"
                   and case["artwork_id"] in row["metadata"]["record_ids"]]
        
        if not exhibit or any(row["metadata"]["rooms"] != [case["room"]] for row in exhibit):
            raise ValueError("Scenario artwork or exhibition room differs from corpus")

        if dataset.get("schema_version") == "gta-evaluation-cases-v2":
            # A parent-document label does not establish which of its chunks is sufficient.
            # Validate both direct and supplementary documents against the search scope.
            for parent in case["qrels"]:
                if any(case["room"] not in row["metadata"]["rooms"] for row in by_parent[parent]):
                    raise ValueError("Labeled document is outside the search room")
            continue
        
        for group in case["gold_groups"]:
            for alternative in group["alternatives"]:
                for key in alternative:
                    row = corpus[dataset["references"][key]["chunk_id"]]
                    if case["room"] not in row["metadata"]["rooms"]:
                        raise ValueError("Gold evidence is outside the search room")
                    
    return corpus
