"""
기존 room Hybrid T6 하위 10문항을 Cohere로 재정렬하고 전후 지표를 출력합니다.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from statistics import mean

import httpx

from .. import cohere
from .cases import load_cases
from .metrics import score_case

MODEL = cohere.DEFAULT_MODEL
CASES = Path(__file__).with_name("data") / "scenario_cases_v2_corpus.json"
BASELINE = Path("data/artifacts/knowledge-index/evaluation-20261119-002434-wQ9Aw0/room-hybrid-summary.json")
CASE_IDS = (
    "S08-T6-04", "S13-T6-01", "S08-T6-02", "S05-T6-01", "S05-T6-03",
    "S06-T6-01", "S10-T6-01", "S03-T6-03", "S04-T6-04", "S06-T6-02",
)
# Retrieval 테스트에서 지표가 가장 낮게 나왔던 질문들입니다.


def prepare(summary, dataset):
    manifest = summary["manifest"]
    settings = manifest["settings"]
    if (manifest["dataset_sha256"] != dataset["sha256"]
            or manifest["corpus_sha256"] != dataset["corpus_sha256"]
            or manifest["search_scope"] != "room" or manifest["answer_generation"]
            or settings["retrieval_mode"] != "hybrid" or settings["rerank_enabled"]):
        raise ValueError("고정 평가셋과 일치하는 room Hybrid 기준 실행이 필요합니다.")

    cases = {case["id"]: case for case in dataset["cases"]}
    rows = {row["case_id"]: row for row in summary["cases"]}
    if len(rows) != len(summary["cases"]):
        raise ValueError("기준 실행에 중복 문항이 있습니다.")
    
    prepared = []
    for case_id in CASE_IDS:
        case, row = cases[case_id], rows[case_id]
        candidates = row["candidates"][:20]
        query = row["retrieval_query"]

        if (case["type"] != "T6" or row["question"] != case["question"]
                or row["status"] != "completed" or row["run_id"] != manifest["run_id"]
                or not isinstance(query, str) or not query.strip()
                or len({item["chunk_id"] for item in candidates}) != 20
                or any(not item["title"].strip() for item in candidates)):
            raise ValueError(f"{case_id}: 기준 실행 입력이 올바르지 않습니다.")
        
        before = measure(case, candidates, dataset["references"])
        prepared.append((case, query, candidates, before))

    return prepared


def measure(case, ranked, references):
    result = {"status": "completed", "retrieval_status": "found",
              "candidates": ranked, "final_evidence": ranked[:5]}
    score = score_case(case, result, references)["t6_ndcg_at_10"]

    if score is None:
        raise ValueError(f"{case['id']}: 평가할 T6 라벨이 부족합니다.")
    
    ranks = [i for i, item in enumerate(ranked, 1) if case["qrels"][item["chunk_id"]] == 1]
    
    return {"ndcg_at_10": score, "background_ranks": ranks, "hit_at_5": any(i <= 5 for i in ranks),
            "top_5": [item["chunk_id"] for item in ranked[:5]]}


def rerank(client, query, candidates):
    documents = [f"{item['title']}\n{item['text']}" for item in candidates]
    response = client.post(cohere.URL, json=cohere.request_body(MODEL, query, documents))

    response.raise_for_status()
    indices = cohere.result_order(response.json(), len(candidates))
    
    return [candidates[i] for i in indices]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=BASELINE, help="기존 room Hybrid summary JSON")
    args = parser.parse_args()
    dataset = load_cases(CASES)
    prepared = prepare(json.loads(args.baseline.read_text(encoding="utf-8")), dataset)
    key = os.environ.get("RAG_RERANKER_API_KEY", "").strip()

    if not key:
        parser.error("apps/core/.env의 RAG_RERANKER_API_KEY를 실행 환경에 로드하세요.")

    before_all, after_all = [], []
    with httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=30) as client:
        for index, (case, query, candidates, before) in enumerate(prepared):
            if index:
                time.sleep(7)
            try:
                ranked = rerank(client, query, candidates)
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                print(f"{case['id']} 요청 실패 (시도 {index + 1}/10): {exc}", file=sys.stderr)
                return 1
            
            after = measure(case, ranked, dataset["references"])
            print(json.dumps({"case_id": case["id"], "question": case["question"],
                              "before": before, "after": after}, ensure_ascii=False), flush=True)
            before_all.append(before)
            after_all.append(after)
            
    for label, results in (("before", before_all), ("after", after_all)):
        print(f"{label}: T6 nDCG@10={mean(r['ndcg_at_10'] for r in results):.4f}, "
              f"background Hit@5={sum(r['hit_at_5'] for r in results)}/{len(results)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
