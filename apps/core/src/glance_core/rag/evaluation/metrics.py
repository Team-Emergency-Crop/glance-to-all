"""
부모 문서의 검색 순위와 실제 반환 청크의 필수 근거 충족을 별도로 계산합니다.

저장된 결과만으로 채점하며, 생성 답변의 의미적 정확성을 자동 판정하지 않습니다.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict

from .cases import digest


def document_ranking(candidates: list[dict]) -> list[str]:
    """
    후보의 최초 등장 순서를 유지하며 중복된 parent_doc_id를 제거합니다.
    """
    return list(dict.fromkeys(c["parent_doc_id"] for c in candidates))


def evidence_covered(case: dict, candidates: list[dict], references: dict) -> bool:
    """
    전달받은 청크 집합이 모든 필수 사실 그룹을 충족하는지 확인합니다.
    그룹 사이는 AND, 대체 경로 사이는 OR이며 선택한 경로의 청크는 모두 필요합니다.
    부모 문서뿐 아니라 청크 ID와 본문 해시까지 일치해야 근거로 인정합니다.
    """
    actual = {(c["chunk_id"], c["parent_doc_id"], digest(c["text"])) for c in candidates}

    def present(key):
        """
        지정한 정답 청크의 ID·부모 문서·본문 해시가 반환 근거에 있는지 확인합니다.
        """
        r = references[key]
        return (r["chunk_id"], r["parent_doc_id"], r["text_sha256"]) in actual
    
    return bool(case["gold_groups"]) and all(
        any(all(present(key) for key in alternative) for alternative in group["alternatives"])
        for group in case["gold_groups"])


def documents_covered(case: dict, candidates: list[dict]) -> bool:
    """문서의 도달 여부만 검사합니다. 반환 청크가 사실을 담았다는 판정은 아닙니다."""
    actual = {c["parent_doc_id"] for c in candidates}
    groups = case["gold_document_groups"]
    return bool(groups) and all(
        any(set(alternative).issubset(actual) for alternative in group["alternatives"])
        for group in groups)


def score_case(case: dict, result: dict, references: dict) -> dict:
    """
    정상 완료한 평가 대상의 검색 지표를 계산하고 제외 사례에는 사유를 남깁니다.
    Recall·MRR은 관련도 2 문서, nDCG는 전체 관련도 등급을 사용합니다.
    All-Evidence는 상위 10개 부모의 실제 청크로, 최종 생성 근거의 충족은 따로 계산합니다.
    문서 라벨만 있는 v2는 청크 지표를 미측정으로 두고 문서 도달 지표를 별도로 계산합니다.
    """
    if result["status"] != "completed":
        return {"eligible": False, "exclusion": result["status"]}
    
    if not case["retrieval_eligible"]:
        return {"eligible": False, "exclusion": case["answerability"]}
    
    candidates = result["candidates"]
    ranking = document_ranking(candidates)
    qrels = case["qrels"]
    relevant = {doc for doc, grade in qrels.items() if grade == 2}
    recall = len(relevant.intersection(ranking[:5])) / len(relevant)
    rr = next((1 / rank for rank, doc in enumerate(ranking[:10], 1) if doc in relevant), 0.0)

    def dcg(grades):
        """
        각 관련도에 2**grade - 1의 이득을 주고 log2(순위 + 1)로 할인해 합산합니다.
        """
        return sum((2 ** grade - 1) / math.log2(i + 2) for i, grade in enumerate(grades))
    
    ideal = dcg(sorted(qrels.values(), reverse=True)[:10])
    top_docs = set(ranking[:10])
    top_chunks = [c for c in candidates if c["parent_doc_id"] in top_docs]
    document_labels = case.get("annotation_unit") == "parent_document"

    metrics = {"eligible": True, "recall_at_5": recall, "mrr_at_10": rr,
            "ndcg_at_10": dcg([qrels.get(doc, 0) for doc in ranking[:10]]) / ideal,
            "all_evidence_hit_at_10": (int(evidence_covered(case, top_chunks, references))
                                       if not document_labels and case["all_evidence_eligible"] else None),
            "final_evidence_complete": (None if document_labels else
                                        evidence_covered(case, result["final_evidence"], references)),
            "relevant_documents": len(relevant), "retrieved_documents": len(ranking),
            "retrieval_status": result["retrieval_status"]}
    if document_labels:
        metrics.update(
            all_documents_hit_at_10=int(documents_covered(case, top_chunks)),
            final_documents_complete=documents_covered(case, result["final_evidence"]))
    return metrics


def aggregate(rows: list[dict]) -> dict:
    """
    사례 상태·제외 사유와 지표별 유효 표본 수·평균을 집계합니다.
    지연의 p50·p95는 정상 완료한 턴의 정렬된 측정값에서 ceil(N * p)번째 값을 사용합니다.
    """
    metrics = ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10")
    if any("all_documents_hit_at_10" in r["metrics"]
           or r.get("review_rubric", {}).get("annotation_unit") == "parent_document" for r in rows):
        metrics += ("all_documents_hit_at_10", "final_documents_complete")
    result = {"cases": len(rows), "status_counts": dict(Counter(r["status"] for r in rows)),
              "retrieval_status_counts": dict(Counter(r.get("retrieval_status", "not_run") for r in rows)),
              "exclusions": dict(Counter(r["metrics"]["exclusion"] for r in rows if not r["metrics"]["eligible"]))}
    
    for name in metrics:
        values = [r["metrics"][name] for r in rows if r["metrics"].get(name) is not None]
        result[name] = {"mean": sum(values) / len(values) if values else None, "n": len(values)}

    for name in ("elapsed_ms", "first_text_ms"):
        values = sorted(r[name] for r in rows if r["status"] == "completed" and r.get(name) is not None)
        result[name] = {"n": len(values), **{p: values[math.ceil(len(values) * q) - 1] if values else None
                                            for p, q in (("p50", .5), ("p95", .95))}}
    return result


def score_records(dataset: dict, records: list[dict]) -> dict:
    """
    manifest의 버전·실행 ID·예상 사례와 결과를 대조한 뒤 개별·그룹별 지표를 계산합니다.
    중복·예상 밖 결과는 거절하고, 누락 사례는 목록과 complete 상태에 반영합니다.
    complete는 모든 예상 결과 행이 있다는 뜻이며 실행 성공이나 답변 품질 합격이 아닙니다.
    """
    if not records or records[0].get("type") != "manifest":
        raise ValueError("Results must start with a manifest")
    
    manifest = records[0]
    if manifest["dataset_sha256"] != dataset["sha256"] or manifest["corpus_sha256"] != dataset["corpus_sha256"]:
        raise ValueError("Result and dataset versions differ")
    
    by_id = {c["id"]: c for c in dataset["cases"]}
    expected = manifest["expected_case_ids"]
    if not expected or len(expected) != len(set(expected)) or any(k not in by_id for k in expected):
        raise ValueError("Invalid expected cases")
    
    seen, rows, groups, scenarios, types = set(), [], defaultdict(list), defaultdict(list), defaultdict(list)
    for result in records[1:]:
        key = result["case_id"]

        if (result.get("type") != "case" or result["run_id"] != manifest["run_id"]
                or key not in expected or key in seen):
            raise ValueError("Duplicate, unexpected, or foreign result")
        
        if result["status"] not in ("completed", "error", "timeout", "blocked", "precondition_unmet", "cancelled"):
            raise ValueError("Unknown result status")
        
        if result["status"] == "completed":
            if result.get("retrieval_status") not in ("found", "empty", "not_requested", "unavailable"):
                raise ValueError("Unknown target retrieval status")
            
            for field in ("candidates", "final_evidence"):
                if not isinstance(result.get(field), list):
                    raise ValueError("Missing evidence list")
                
                for item in result[field]:
                    if any(not isinstance(item.get(k), str) or not item[k]
                           for k in ("chunk_id", "parent_doc_id", "text")):
                        raise ValueError("Malformed result evidence")
                    
        seen.add(key)
        case = by_id[key]
        row = {**result, "metrics": score_case(case, result, dataset["references"]),
               "review_rubric": {k: case.get(k) for k in
                   ("answerability", "expected_behavior", "evidence_notes", "gold_groups", "annotated_refs")}}
        if case.get("annotation_unit") == "parent_document":
            row["review_rubric"].update(annotation_unit="parent_document",
                                        gold_document_groups=case["gold_document_groups"])
        
        rows.append(row)
        groups[case["answerability"]].append(row)
        scenarios[case.get("scenario_id", "unspecified")].append(row)
        types[case.get("type", "unspecified")].append(row)

    missing = [key for key in expected if key not in seen]
    
    return {"manifest": manifest, "complete": not missing, "missing_case_ids": missing,
            "summary": aggregate(rows), "by_answerability": {k: aggregate(v) for k, v in groups.items()},
            "by_scenario": {k: aggregate(v) for k, v in scenarios.items()},
            "by_question_type": {k: aggregate(v) for k, v in types.items()},
            "cases": rows, "answer_quality": ("not_applicable; answer generation disabled"
                if manifest.get("answer_generation") is False else
                "unreviewed; retrieval metrics do not grade generated claims")}
