"""
청크 단위 검색 순위와 필수 근거 충족을 계산합니다.
제출한 최초 평가셋의 부모 문서 단위 재채점도 유지합니다.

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


def score_case(case: dict, result: dict, references: dict, *, search_scope: str = "room") -> dict:
    """
    정상 완료한 평가 대상의 검색 지표를 계산하고 제외 사례에는 사유를 남깁니다.
    새 스키마는 청크 지표로 분기합니다. 아래의 부모 문서 순위 계산은 최초 스키마 전용입니다.
    """
    if case.get("annotation_unit") == "chunk":
        return _score_chunk_case(case, result, references, search_scope=search_scope)
    if search_scope != "room":
        raise ValueError("Legacy evaluation supports room search only")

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

    metrics = {"eligible": True, "recall_at_5": recall, "mrr_at_10": rr,
            "ndcg_at_10": dcg([qrels.get(doc, 0) for doc in ranking[:10]]) / ideal,
            "all_evidence_hit_at_10": (int(evidence_covered(case, top_chunks, references))
                                       if case["all_evidence_eligible"] else None),
            "final_evidence_complete": evidence_covered(case, result["final_evidence"], references),
            "relevant_documents": len(relevant), "retrieved_documents": len(ranking),
            "retrieval_status": result["retrieval_status"]}
    return metrics


def aggregate(rows: list[dict]) -> dict:
    """
    사례 상태·제외 사유와 지표별 유효 표본 수·평균을 집계합니다.
    지연의 p50·p95는 정상 완료한 턴의 정렬된 측정값에서 ceil(N * p)번째 값을 사용합니다.
    """
    metrics = ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10")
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
    if dataset.get("schema_version") == "gta-retrieval-cases-v2":
        return _score_chunk_records(dataset, records)

    if not records or records[0].get("type") != "manifest":
        raise ValueError("Results must start with a manifest")
    
    manifest = records[0]
    if manifest_search_scope(manifest) != "room":
        raise ValueError("Legacy evaluation supports room search only")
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


PRIMARY_METRICS = ("recall_at_5", "mrr_at_10", "ndcg_at_10", "all_evidence_hit_at_10")
CHUNK_METRICS = (*PRIMARY_METRICS, "t6_ndcg_at_10")
RUN_STATUSES = {"completed", "error", "timeout", "blocked", "precondition_unmet", "cancelled"}


def chunk_ranking(candidates: list[dict]) -> list[dict]:
    """Keep first occurrence of each chunk; distinct chunks of one parent keep their ranks."""
    seen, ranking = set(), []
    for candidate in candidates:
        if candidate["chunk_id"] not in seen:
            seen.add(candidate["chunk_id"])
            ranking.append(candidate)
    return ranking


def manifest_search_scope(manifest: dict) -> str:
    """Old records were room-scoped; contradictory explicit metadata is not silently accepted."""
    settings = manifest.get("settings", {})
    if not isinstance(settings, dict):
        raise ValueError("Invalid recorded settings")
    top = manifest.get("search_scope")
    configured = settings.get("search_scope")
    for value in (top, configured):
        if value is not None and value not in ("room", "corpus"):
            raise ValueError("Unknown recorded search scope")
    if top is not None and configured is not None and top != configured:
        raise ValueError("Recorded search scopes disagree")
    return top if top is not None else configured if configured is not None else "room"


def _searchable_chunks(case: dict, references: dict, search_scope: str) -> set[str]:
    if search_scope == "corpus":
        return set(references)
    if search_scope != "room":
        raise ValueError("Unknown search scope")
    if "room" in case and all(isinstance(ref.get("rooms"), list) for ref in references.values()):
        return {key for key, ref in references.items() if case["room"] in ref["rooms"]}
    # Standalone legacy unit fixtures do not contain location metadata. Production
    # chunk datasets always have rooms, as enforced by load_cases/load_corpus.
    return set(case["qrels"])


def judgment_coverage(case: dict, references: dict, search_scope: str) -> dict:
    """Coverage of the selected search universe; this never invents relevance labels."""
    searchable = _searchable_chunks(case, references, search_scope)
    judged = searchable.intersection(case["qrels"])
    return {"search_scope": search_scope, "search_scope_chunk_count": len(searchable),
            "judged_scope_chunk_count": len(judged),
            "unjudged_scope_chunk_count": len(searchable) - len(judged),
            "judgment_complete": searchable.issubset(case["qrels"])}


def _checked_chunks(case: dict, chunks: object, references: dict, *, search_scope: str) -> list[dict]:
    """Validate corpus identity separately from judgments. Missing judgments are never grade zero."""
    if not isinstance(chunks, list):
        raise ValueError("Missing evidence list")
    searchable = _searchable_chunks(case, references, search_scope)
    for chunk in chunks:
        if (not isinstance(chunk, dict)
                or any(not isinstance(chunk.get(key), str) or not chunk[key]
                       for key in ("chunk_id", "parent_doc_id", "text"))):
            raise ValueError("Malformed result evidence")
        key = chunk["chunk_id"]
        ref = references.get(key)
        if not isinstance(ref, dict):
            raise ValueError("Returned chunk is absent from the frozen corpus")
        if key not in searchable:
            raise ValueError("Returned chunk is outside the search scope")
        if search_scope == "room" and key not in case["qrels"]:
            raise ValueError("Returned room chunk is unjudged")
        if (ref["chunk_id"] != key or ref["parent_doc_id"] != chunk["parent_doc_id"]
                or ref["text_sha256"] != digest(chunk["text"])):
            raise ValueError("Returned chunk identity or text differs from the labeled corpus")
    return chunk_ranking(chunks)


def _dcg(grades: list[int]) -> float:
    return sum((2 ** grade - 1) / math.log2(rank + 1)
               for rank, grade in enumerate(grades, 1))


def _missing_facts(case: dict, chunks: list[dict]) -> list[str]:
    actual = {chunk["chunk_id"] for chunk in chunks}
    return [group["fact"] for group in case["gold_groups"]
            if not any(set(alternative).issubset(actual) for alternative in group["alternatives"])]


def _score_chunk_case(case: dict, result: dict, references: dict, *, search_scope: str = "room") -> dict:
    kind = case["type"]
    if kind not in {"T1", "T2", "T3", "T4", "T5", "T6"}:
        raise ValueError("Unknown chunk question type")
    base = {name: None for name in CHUNK_METRICS}
    base.update(eligible=False, annotation_unit="chunk", final_evidence_complete=None,
                unjudged_returned_chunk_ids=None, **judgment_coverage(case, references, search_scope))
    if "search_scope" in result and result["search_scope"] != search_scope:
        raise ValueError("Case search scope differs from the run manifest")
    if result["status"] != "completed":
        return {**base, "exclusion": result["status"]}
    if result.get("retrieval_status") not in ("found", "empty"):
        raise ValueError("Completed chunk evaluation must perform retrieval")
    if (result.get("answer") is not None or result.get("answer_generation", False) is not False
            or result.get("first_text_ms") is not None):
        raise ValueError("Chunk evaluation must not generate answers")
    candidates = _checked_chunks(case, result.get("candidates"), references, search_scope=search_scope)
    final = _checked_chunks(case, result.get("final_evidence"), references, search_scope=search_scope)
    if not {chunk["chunk_id"] for chunk in final}.issubset({chunk["chunk_id"] for chunk in candidates}):
        raise ValueError("Final evidence contains a chunk absent from candidates")
    if (result["retrieval_status"] == "found") != bool(candidates):
        raise ValueError("Retrieval status disagrees with returned candidates")
    qrels = case["qrels"]
    relevant = {key for key, grade in qrels.items() if grade == 2}
    base.update(relevant_chunks=len(relevant) if base["judgment_complete"] else None,
                labeled_direct_chunks=len(relevant), retrieved_chunks=len(candidates),
                retrieval_status=result["retrieval_status"],
                evaluation_ranking=[chunk["chunk_id"] for chunk in candidates],
                unjudged_returned_chunk_ids=[chunk["chunk_id"] for chunk in candidates if chunk["chunk_id"] not in qrels])
    if not base["judgment_complete"]:
        # Even a fully judged returned list cannot establish the corpus Recall
        # denominator / ideal DCG / complete set of valid alternatives.
        return {**base, "exclusion": "incomplete_judgments",
                "t6_na_reason": "incomplete_judgments" if kind == "T6" else None}
    ideal = _dcg(sorted(qrels.values(), reverse=True)[:10])
    ndcg = _dcg([qrels[chunk["chunk_id"]] for chunk in candidates[:10]]) / ideal if ideal else None
    if kind == "T6":
        if relevant or case["gold_groups"]:
            raise ValueError("T6 cannot contain direct evidence or required fact groups")
        return {**base, "exclusion": "T6_primary_not_applicable", "t6_ndcg_at_10": ndcg,
                "t6_na_reason": "no_grade_1_background" if ideal == 0 else None}
    if not relevant or not case["gold_groups"]:
        raise ValueError("T1-T5 need direct evidence and required fact groups")
    ranking = [chunk["chunk_id"] for chunk in candidates]
    reciprocal = next((1 / rank for rank, key in enumerate(ranking[:10], 1) if key in relevant), 0.0)
    missing_top10 = _missing_facts(case, candidates[:10])
    missing_final = _missing_facts(case, final)
    return {**base, "eligible": True,
            "recall_at_5": len(relevant.intersection(ranking[:5])) / len(relevant),
            "mrr_at_10": reciprocal, "ndcg_at_10": ndcg,
            "all_evidence_hit_at_10": int(not missing_top10),
            "final_evidence_complete": not missing_final,
            "missing_facts_at_10": missing_top10, "missing_facts_final": missing_final}


def _chunk_aggregate(rows: list[dict], planned: list[dict], references: dict, search_scope: str) -> dict:
    """Report denominators and execution failures separately from T6 metric inapplicability."""
    planned_ids = [case["id"] for case in planned]
    recorded = {row["case_id"] for row in rows}
    completed = [row for row in rows if row["status"] == "completed"]
    primary_planned = [case for case in planned if case["type"] != "T6"]
    t6_planned = [case for case in planned if case["type"] == "T6"]
    t6_background = [case for case in t6_planned if 1 in case["qrels"].values()]
    t6_judged = [case for case in t6_planned
                if judgment_coverage(case, references, search_scope)["judgment_complete"]]
    incomplete = [case["id"] for case in planned
                  if not judgment_coverage(case, references, search_scope)["judgment_complete"]]
    unscored = [row["case_id"] for row in completed
                if row["metrics"].get("exclusion") == "incomplete_judgments"]
    unjudged_returned = [row for row in completed if row["metrics"].get("unjudged_returned_chunk_ids")]
    summary = {"cases": len(rows), "planned_cases": len(planned), "recorded_cases": len(rows),
               "completed_cases": len(completed), "failed_cases": len(rows) - len(completed),
               "missing_cases": len(planned) - len(rows),
               "missing_case_ids": [key for key in planned_ids if key not in recorded],
               "primary_planned_cases": len(primary_planned), "t6_planned_cases": len(t6_planned),
               "t6_ndcg_planned_cases": len(t6_background),
               "t6_no_background_cases": sum(1 not in case["qrels"].values() for case in t6_judged),
               "t6_ndcg_eligible_planned_cases": sum(1 in case["qrels"].values() for case in t6_judged),
               "t6_judgment_incomplete_cases": len(t6_planned) - len(t6_judged),
               "status_counts": dict(Counter(row["status"] for row in rows)),
               "retrieval_status_counts": dict(Counter(row.get("retrieval_status", "not_run") for row in rows)),
               "exclusions": dict(Counter(row["status"] for row in rows if row["status"] != "completed"))}
    summary.update(search_scope=search_scope,
                   judgment_complete_planned_cases=len(planned) - len(incomplete),
                   judgment_incomplete_planned_cases=len(incomplete),
                   judgment_incomplete_case_ids=incomplete,
                   judgments_complete=not incomplete,
                   unscored_judgment_cases=len(unscored), unscored_judgment_case_ids=unscored,
                   unjudged_returned_cases=len(unjudged_returned),
                   unjudged_returned_occurrences=sum(len(row["metrics"]["unjudged_returned_chunk_ids"])
                                                     for row in unjudged_returned),
                   scoring_exclusions={"incomplete_judgments": len(unscored)} if unscored else {})
    for name in CHUNK_METRICS:
        measured = [row for row in rows if row["metrics"].get(name) is not None]
        values = [row["metrics"][name] for row in measured]
        summary[name] = {"mean": sum(values) / len(values) if values else None, "n": len(values),
                         "case_ids": [row["case_id"] for row in measured]}
    for name in ("elapsed_ms", "first_text_ms"):
        values = []
        for row in completed:
            value = row.get(name)
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                    raise ValueError("Invalid elapsed time")
                values.append(value)
        values.sort()
        summary[name] = {"n": len(values), **{p: values[math.ceil(len(values) * q) - 1] if values else None
                                             for p, q in (("p50", .5), ("p95", .95))}}
    return summary


def _score_chunk_records(dataset: dict, records: list[dict]) -> dict:
    if not records or records[0].get("type") != "manifest":
        raise ValueError("Results must start with a manifest")
    manifest = records[0]
    search_scope = manifest_search_scope(manifest)
    if manifest["dataset_sha256"] != dataset["sha256"] or manifest["corpus_sha256"] != dataset["corpus_sha256"]:
        raise ValueError("Result and dataset versions differ")
    if manifest.get("answer_generation") is not False:
        raise ValueError("Chunk evaluation manifest must disable answer generation")
    by_id = {case["id"]: case for case in dataset["cases"]}
    expected = manifest["expected_case_ids"]
    if (not isinstance(expected, list) or not expected
            or any(not isinstance(key, str) or key not in by_id for key in expected)
            or len(expected) != len(set(expected))):
        raise ValueError("Invalid expected cases")
    if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"]:
        raise ValueError("Missing run ID")
    seen, rows = set(), []
    grouped_rows, grouped_plans = defaultdict(list), defaultdict(list)
    scenario_rows, scenario_plans = defaultdict(list), defaultdict(list)
    for key in expected:
        case = by_id[key]
        grouped_plans[case["type"]].append(case)
        scenario_plans[case.get("scenario_id", "unspecified")].append(case)
    for result in records[1:]:
        key = result["case_id"]
        if (result.get("type") != "case" or result.get("run_id") != manifest["run_id"]
                or key not in expected or key in seen):
            raise ValueError("Duplicate, unexpected, or foreign result")
        if result.get("status") not in RUN_STATUSES:
            raise ValueError("Unknown result status")
        case = {**by_id[key], "annotation_unit": "chunk"}
        metrics = _score_chunk_case(case, result, dataset["references"], search_scope=search_scope)
        row = {**result, "metrics": metrics,
               "review_rubric": {name: case.get(name) for name in
                    ("type", "annotation_unit", "gold_groups", "unanswerable_reason", "alternative_scope")}}
        seen.add(key)
        rows.append(row)
        grouped_rows[case["type"]].append(row)
        scenario_rows[case.get("scenario_id", "unspecified")].append(row)
    missing = [key for key in expected if key not in seen]
    return {"manifest": manifest, "complete": not missing, "missing_case_ids": missing,
            "search_scope": search_scope,
            "summary": _chunk_aggregate(rows, [by_id[key] for key in expected], dataset["references"], search_scope),
            "by_question_type": {kind: _chunk_aggregate(grouped_rows[kind], cases, dataset["references"], search_scope)
                                 for kind, cases in grouped_plans.items()},
            "by_scenario": {kind: _chunk_aggregate(scenario_rows[kind], cases, dataset["references"], search_scope)
                            for kind, cases in scenario_plans.items()},
            "cases": rows, "answer_quality": "not_applicable; answer generation disabled"}
