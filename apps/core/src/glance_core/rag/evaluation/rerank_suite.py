"""
저장된 전시실 검색 후보로 Dense·BM25·Hybrid의 Cohere Reranker 적용 전후를 비교합니다.
"""

import argparse
import fcntl
import json
import math
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile

import httpx

from .cases import digest, load_cases, read_json
from .metrics import PRIMARY_METRICS, score_case
from .rerank_replay import CASES, MODEL, rerank

ARTIFACTS = Path("data/artifacts/knowledge-index")
BASELINE = ARTIFACTS / "evaluation-20261119-002434-wQ9Aw0"
OUTPUT = ARTIFACTS / "rerank-v1-room-312"
MODES = ("dense", "bm25", "hybrid")
INTERVAL_SECONDS = 7


def measure(case, candidates, references):
    top = candidates[:5]
    result = {"status": "completed", "retrieval_status": "found", "candidates": candidates, "final_evidence": top}
    metrics = score_case(case, result, references, search_scope="room")

    if case["type"] == "T6":
        return {"t6_ndcg_at_10": metrics["t6_ndcg_at_10"],
                "background_hit_at_5": int(any(case["qrels"][e["chunk_id"]] == 1 for e in top))}
    
    return {key: metrics[key] for key in (*PRIMARY_METRICS, "final_evidence_complete")}


@dataclass
class Job:
    case: dict
    mode: str
    query: str
    candidates: list
    fingerprint: str
    before: dict

    @property
    def path(self):
        return OUTPUT / f"{self.mode}-{self.case['id']}.json"


def prepare(dataset):
    cases = {c["id"]: c for c in dataset["cases"]}
    if len(cases) != 312:
        raise ValueError("312문항 평가셋이 필요합니다.")
    
    jobs = []
    common_queries = {}
    for mode in MODES:
        report = read_json(BASELINE / f"room-{mode}-summary.json")
        manifest = report["manifest"]
        settings = manifest["settings"]
        if (not report["complete"] or manifest["dataset_sha256"] != dataset["sha256"]
                or manifest["corpus_sha256"] != dataset["corpus_sha256"] or manifest["answer_generation"]
                or manifest["search_scope"] != "room" or settings["retrieval_mode"] != mode
                or settings["qdrant_collection"] != "glance_text_hybrid_v1" or settings["rerank_enabled"]):
            raise ValueError(f"{mode}: 기준 실행 설정 또는 KB가 다릅니다.")
        
        rows = {r["case_id"]: r for r in report["cases"]}
        if rows.keys() != cases.keys() or len(report["cases"]) != len(cases):
            raise ValueError(f"{mode}: 기준 실행의 문항이 누락되거나 중복됐습니다.")
        
        for case_id, case in cases.items():
            row = rows[case_id]
            query = row["retrieval_query"]
            context = (query, row["input_context_sha256"], manifest["query_source"]["sha256"])
            if (not query.strip() or not row["query_reused"] or row["question"] != case["question"]
                    or row["run_id"] != manifest["run_id"] or row["status"] != "completed"
                    or common_queries.setdefault(case_id, context) != context):
                raise ValueError(f"{mode}/{case_id}: 저장된 검색어나 문맥이 다릅니다.")
            
            candidates = row["candidates"][:20]
            ids = [e["chunk_id"] for e in candidates]
            if (not ids or len(ids) != len(set(ids)) or ids[:5] != [e["chunk_id"] for e in row["final_evidence"]]
                    or any(e["title"] != dataset["references"][e["chunk_id"]]["title"] for e in candidates)):
                raise ValueError(f"{mode}/{case_id}: 검색 후보가 올바르지 않습니다.")
            
            before = measure(case, candidates, dataset["references"])
            for metric, value in before.items():
                if metric != "background_hit_at_5" and not math.isclose(value, row["metrics"][metric], abs_tol=1e-10):
                    raise ValueError(f"{mode}/{case_id}: {metric} 기준 점수가 다릅니다.")
            
            documents = [f"{e['title']}\n{e['text']}" for e in candidates]
            # 기존 체크포인트의 입력 지문을 재현하기 위해 구분자에 공백을 넣지 않은 UTF-8 JSON을 사용합니다.
            identity = [MODEL, dataset["sha256"], manifest["run_id"], case_id, query, ids, documents]
            fingerprint = digest(json.dumps(identity, ensure_ascii=False, separators=(",", ":")))
            jobs.append(Job(case, mode, query, candidates, fingerprint, before))
    
    return jobs


def restore(job, references):
    saved = read_json(job.path)
    by_id = {e["chunk_id"]: e for e in job.candidates}
    ranked = saved["ranked"]
    if (saved["fingerprint"] != job.fingerprint or saved["candidates"] != list(by_id)
            or sorted(ranked) != sorted(by_id)):
        raise ValueError(f"{job.path}: 저장된 입력 또는 순위가 다릅니다.")
    
    return measure(job.case, [by_id[key] for key in ranked], references)


def save(path, data):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, allow_nan=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            name.replace(path)
        finally:
            name.unlink(missing_ok=True)


def summarize(jobs, scores):
    samples = defaultdict(list)
    for job in jobs:
        for group in ("overall", job.case["type"]):
            for key, before in job.before.items():
                samples[job.mode, group, key].append((before, scores[job.path][key]))
    
    metrics = {}
    for (mode, group, key), pairs in samples.items():
        before, after = map(mean, zip(*pairs))
        metrics.setdefault(mode, {}).setdefault(group, {})[key] = {
            "n": len(pairs), "before": before, "after": after, "delta": after - before,
        }

    return {"model": MODEL, "baseline": str(BASELINE), "count": len(jobs), "metrics": metrics}


def run(jobs, scores, references):
    state = OUTPUT / "last-request.json"
    last = read_json(state)["started_ms"] / 1000 if state.exists() else 0
    next_start = time.monotonic() + max(0, last + INTERVAL_SECONDS - time.time())
    key = os.environ.get("RAG_RERANKER_API_KEY", "").strip()
    if not key and len(scores) < len(jobs):
        raise ValueError("RAG_RERANKER_API_KEY를 설정하세요.")
    
    with httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=60) as client:
        for job in jobs:
            if job.path in scores:
                continue

            time.sleep(max(0, next_start - time.monotonic()))
            case_id = job.case["id"]
            save(state, {"started_ms": math.ceil(time.time() * 1000), "mode": job.mode, "case_id": case_id})
            started = time.monotonic()
            next_start = started + INTERVAL_SECONDS
            ranked = rerank(client, job.query, job.candidates)
            elapsed_ms = round((time.monotonic() - started) * 1000)
            after = measure(job.case, ranked, references)
            save(job.path, {"fingerprint": job.fingerprint, "model": MODEL, "mode": job.mode, "case_id": case_id,
                            "type": job.case["type"], "query": job.query, "candidates": [e["chunk_id"] for e in job.candidates],
                            "ranked": [e["chunk_id"] for e in ranked], "before": job.before, "after": after,
                            "elapsed_ms": elapsed_ms})
            scores[job.path] = after
            print(f"{len(scores)}/{len(jobs)} {job.mode}/{case_id}", flush=True)

    save(OUTPUT / "summary.json", summarize(jobs, scores))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="기준 실행과 기존 체크포인트를 로컬에서 검증")
    group.add_argument("--run", action="store_true", help="미완료 문항의 Cohere 평가 시작 또는 재개")
    args = parser.parse_args()
    dataset = load_cases(CASES)
    jobs = prepare(dataset)
    references = dataset["references"]

    def checkpoints():
        scores = {job.path: restore(job, references) for job in jobs if job.path.exists()}
        print(f"기준 {len(jobs)}건 검증, 완료 {len(scores)}건, 남은 요청 {len(jobs) - len(scores)}건", flush=True)
        return scores

    if args.check:
        checkpoints()
        return
    
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with (OUTPUT / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("같은 평가가 이미 실행 중입니다.") from None
        
        run(jobs, checkpoints(), references)


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPStatusError as exc:
        print(f"Cohere HTTP {exc.response.status_code}, Retry-After={exc.response.headers.get('retry-after', '미지정')}",
              file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, httpx.RequestError) as exc:
        sys.exit(str(exc))
