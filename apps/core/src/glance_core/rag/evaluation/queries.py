"""Replay recorded retrieval queries without invoking decision or rewriting models."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from .cases import digest


def input_context(case: dict) -> dict:
    """Only public inputs; labels and evidence annotations never enter a model request."""
    return deepcopy({key: case[key] for key in ("artwork_id", "title", "room", "question")}
                    | {"history": case.get("history", [])})


def context_digest(case: dict) -> str:
    return digest(json.dumps(input_context(case), ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def load_query_replay(path: str | Path, dataset: dict, selected: list[dict]) -> tuple[dict, dict]:
    """Use only successful selected rows from a run of the identical dataset and KB."""
    raw = Path(path).read_bytes()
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
