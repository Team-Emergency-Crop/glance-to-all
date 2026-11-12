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

    if data.get("schema_version") != "gta-evaluation-cases-v1":
        raise ValueError("Unsupported evaluation dataset")
    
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
        
        for grade in case["qrels"].values():
            if type(grade) is not int or grade not in (1, 2):
                raise ValueError("Relevance grade must be 1 or 2")
            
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
        
    parents = {row["parent_doc_id"] for row in rows}
    for case in dataset["cases"]:
        if not set(case["qrels"]).issubset(parents):
            raise ValueError("Relevance label refers to an absent document")
        
        exhibit = [row for row in rows if row["doc_type"] == "exhibit"
                   and case["artwork_id"] in row["metadata"]["record_ids"]]
        
        if not exhibit or any(row["metadata"]["rooms"] != [case["room"]] for row in exhibit):
            raise ValueError("Scenario artwork or exhibition room differs from corpus")
        
        for group in case["gold_groups"]:
            for alternative in group["alternatives"]:
                for key in alternative:
                    row = corpus[dataset["references"][key]["chunk_id"]]
                    if case["room"] not in row["metadata"]["rooms"]:
                        raise ValueError("Gold evidence is outside the search room")
                    
    return corpus
