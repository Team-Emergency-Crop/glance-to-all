"""판단·재작성 모델을 호출하지 않고 저장된 검색어를 재사용합니다."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from .cases import digest, read_json

QUERY_SCHEMA = "gta-retrieval-queries-v1"


def query_artifact(selected: list[dict], queries: dict, *, provenance: dict) -> dict:
    """정답 라벨을 제외한 질문 입력 문맥과 고정 검색어만 결과에 담습니다."""
    if set(queries) != {case["id"] for case in selected} or not selected:
        raise ValueError("Frozen queries must cover the selected cases exactly")
    artifact = {
        "schema_version": QUERY_SCHEMA,
        "status": "completed",
        "provenance": deepcopy(provenance),
        "queries": [{"case_id": case["id"], "input_context": input_context(case),
                     "input_context_sha256": context_digest(case), **queries[case["id"]]}
                    for case in selected],
    }
    _frozen_rows(artifact)
    return artifact


def _frozen_rows(artifact: dict) -> dict:
    """KB 변경은 허용하되 질문 문맥의 변경이나 누락은 허용하지 않습니다."""
    if (not isinstance(artifact, dict) or artifact.get("schema_version") != QUERY_SCHEMA
            or artifact.get("status") != "completed"
            or not isinstance(artifact.get("provenance"), dict)
            or not isinstance(artifact.get("queries"), list) or not artifact["queries"]):
        raise ValueError("Invalid or incomplete frozen query artifact")
    indexed = {}
    for row in artifact["queries"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid frozen query row")
        key, context = row.get("case_id"), row.get("input_context")
        if (not isinstance(key, str) or not key.strip() or key in indexed
                or not isinstance(context, dict)
                or set(context) != {"artwork_id", "title", "room", "question", "history"}
                or any(not isinstance(context.get(k), str) or not context[k].strip()
                       for k in ("artwork_id", "title", "question"))):
            raise ValueError("Invalid or duplicate frozen query context")
        room, history = context["room"], context["history"]
        if (not isinstance(room, dict) or set(room) != {"gallery", "room"}
                or any(not isinstance(v, str) or not v.strip() for v in room.values())
                or not isinstance(history, list)
                or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                       or m["role"] not in ("user", "assistant")
                       or not isinstance(m["content"], str) or not m["content"].strip()
                       for m in history)):
            raise ValueError("Invalid frozen query room or history")
        if row.get("input_context_sha256") != context_digest(context):
            raise ValueError("Frozen query context hash differs")
        query, rewritten = row.get("retrieval_query"), row.get("rewritten_query")
        if ("rewritten_query" not in row or not isinstance(query, str) or not query.strip()
                or (rewritten is not None and not isinstance(rewritten, str))
                or query != ((rewritten or "").strip() or context["question"])):
            raise ValueError("Invalid frozen retrieval query")
        indexed[key] = row
    return indexed


def export_queries(path: str | Path, dataset: dict, selected: list[dict]) -> dict:
    """API 호출 없이 기존 실행 당시의 평가 문항으로 성공한 실행의 검색어를 추출합니다."""
    queries, source = load_query_replay(path, dataset, selected)
    allowed = ("retrieval_policy", "rewrite_mode", "rewrite_model", "decision_model",
               "min_decision_confidence", "retrieval_mode", "search_scope", "qdrant_collection")
    settings = source.get("settings") or {}
    return query_artifact(selected, queries, provenance={
        "origin": "exported_run", "source_result_sha256": source["sha256"],
        "source_run_id": source.get("run_id"),
        "source_dataset_sha256": dataset["sha256"],
        "source_corpus_sha256": dataset["corpus_sha256"],
        "settings": {k: settings[k] for k in allowed if k in settings},
        "prompt_sha256": {"rewrite": (source.get("prompt_sha256") or {}).get("rewrite")},
    })


def input_context(case: dict) -> dict:
    """모델에 제공할 입력만 추출하고 정답 라벨과 근거 주석은 제외합니다."""
    return deepcopy({key: case[key] for key in ("artwork_id", "title", "room", "question")}
                    | {"history": case.get("history", [])})


def context_digest(case: dict) -> str:
    return digest(json.dumps(input_context(case), ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def load_query_replay(path: str | Path, dataset: dict, selected: list[dict]) -> tuple[dict, dict]:
    """독립 JSON은 KB 간 입력 문맥을 대조하고 기존 JSONL은 엄격한 일치 조건을 유지합니다."""
    if dataset.get("schema_version") != "gta-retrieval-cases-v2":
        raise ValueError("Query replay requires a chunk evaluation dataset")
    raw = Path(path).read_bytes()
    try:
        artifact = read_json(path)
    except json.JSONDecodeError:
        artifact = None  # 기존 실행 결과는 단일 JSON 객체가 아닌 여러 JSON 객체로 구성된 JSONL입니다.
    if isinstance(artifact, dict) and artifact.get("schema_version") == QUERY_SCHEMA:
        rows = _frozen_rows(artifact)
        queries = {}
        for case in selected:
            row = rows.get(case["id"])
            if row is None or row["input_context"] != input_context(case):
                raise ValueError("Frozen query missing or question/artwork/history context differs")
            queries[case["id"]] = {k: row[k] for k in ("retrieval_query", "rewritten_query")}
        source = artifact["provenance"]
        return queries, {"sha256": digest(raw), "format": QUERY_SCHEMA,
                         "run_id": source.get("source_run_id"),
                         "settings": source.get("settings"),
                         "prompt_sha256": source.get("prompt_sha256"),
                         "context_validated": True,
                         "source_dataset_sha256": source.get("source_dataset_sha256"),
                         "source_corpus_sha256": source.get("source_corpus_sha256")}
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    if not rows or not isinstance(rows[0], dict) or rows[0].get("type") != "manifest":
        raise ValueError("Query source needs a run manifest")
    manifest = rows[0]
    if (not isinstance(manifest.get("run_id"), str) or not manifest["run_id"]
            or dataset.get("schema_version") != "gta-retrieval-cases-v2"
            or manifest.get("dataset_sha256") != dataset["sha256"]
            or manifest.get("corpus_sha256") != dataset["corpus_sha256"]
            or manifest.get("answer_generation") is not False):
        raise ValueError("Query source dataset, corpus or generation policy differs")
    known = {c["id"] for c in dataset["cases"]}
    expected = manifest.get("expected_case_ids")
    if (not isinstance(expected, list) or not expected
            or any(not isinstance(key, str) for key in expected)
            or len(set(expected)) != len(expected) or not set(expected).issubset(known)):
        raise ValueError("Invalid query source case IDs")
    by_id = {}
    for row in rows[1:]:
        if not isinstance(row, dict):
            raise ValueError("Invalid query source row")
        key = row.get("case_id")
        if (row.get("type") != "case" or row.get("run_id") != manifest.get("run_id")
                or not isinstance(key, str) or key not in expected or key in by_id):
            raise ValueError("Duplicate, unexpected or foreign query source row")
        by_id[key] = row
    queries = {}
    for case in selected:
        row = by_id.get(case["id"])
        if (not row or row.get("status") != "completed"
                or row.get("retrieval_status") not in ("found", "empty")
                or row.get("answer_generation") is not False or row.get("answer") is not None):
            raise ValueError("Selected query source row is missing or unsuccessful")
        if (row.get("input_context_sha256") != context_digest(case)
                or row.get("question") != case["question"]
                or row.get("original_query") != case["question"]
                or row.get("history") != case.get("history", [])):
            raise ValueError("Query source input context differs")
        query, rewritten = row.get("retrieval_query"), row.get("rewritten_query")
        if (not isinstance(query, str) or not query.strip()
                or (rewritten is not None and not isinstance(rewritten, str))
                or query != ((rewritten or "").strip() or case["question"])):
            raise ValueError("Invalid recorded retrieval query")
        queries[case["id"]] = {"retrieval_query": query, "rewritten_query": rewritten}
    return queries, {"sha256": digest(raw), "run_id": manifest["run_id"],
                     "settings": manifest.get("settings"), "prompt_sha256": manifest.get("prompt_sha256")}
