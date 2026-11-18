"""
평가 시나리오와 정답 근거를 읽고 기준 KB와의 정합성을 검증합니다.

기대 답변과 정답 근거는 평가용 데이터이며 모델 요청에 포함하지 않습니다.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path


CHUNK_SCHEMA = "gta-retrieval-cases-v2"
QUESTION_TYPES = ("T1", "T2", "T3", "T4", "T5", "T6")
JUDGMENT_SCOPES = {"all_chunks_in_case_gallery_and_room": "room",
                   "all_chunks_in_corpus": "corpus"}


def judgment_scope(data: dict) -> str:
    """The annotation universe is independent of the runtime search filter."""
    policy = data.get("judgment_policy", {})
    if not isinstance(policy, dict):
        raise ValueError("Invalid judgment policy")
    declared = policy.get("qrels_scope", "all_chunks_in_case_gallery_and_room")
    if not isinstance(declared, str) or declared not in JUDGMENT_SCOPES:
        raise ValueError("Unsupported judgment scope")
    return JUDGMENT_SCOPES[declared]


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _hash(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _room(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == {"gallery", "room"}
            and all(_text(value[key]) for key in ("gallery", "room")))


def minimum_required_chunks(groups: list[dict]) -> int:
    """Return the smallest distinct chunk union satisfying all AND/OR groups."""
    frontier = {frozenset()}
    for group in groups:
        unions = {chosen.union(path) for chosen in frontier for path in group["alternatives"]}
        # A strict superset cannot lead to a smaller solution in later groups.
        frontier = {chosen for chosen in unions if not any(other < chosen for other in unions)}
    return min(map(len, frontier))


def load_cases(path: str | Path) -> dict:
    """Load the submitted legacy dataset or the new chunk-retrieval contract."""
    data = read_json(path)
    if not isinstance(data, dict):
        raise ValueError("Evaluation dataset must be an object")
    if data.get("schema_version") == "gta-evaluation-cases-v1":
        return _load_legacy_cases(path)
    if data.get("schema_version") != CHUNK_SCHEMA:
        raise ValueError("Unsupported evaluation dataset")
    _validate_chunk_dataset(data)
    data["sha256"] = digest(Path(path).read_bytes())
    return data


def _validate_chunk_dataset(data: dict) -> None:
    if (data.get("annotation_unit") != "chunk"
            or not _text(data.get("scenario_version"))
            or not _hash(data.get("corpus_sha256"))
            or type(data.get("corpus_count")) is not int or data["corpus_count"] < 1):
        raise ValueError("Invalid chunk dataset metadata")
    if data.get("ranking_unit", "chunk_id_first_occurrence") != "chunk_id_first_occurrence":
        raise ValueError("Chunk datasets require chunk ranking")
    if data.get("evaluation_cutoff", "ranked_candidates_before_final_k") != "ranked_candidates_before_final_k":
        raise ValueError("Chunk evaluation must precede final-K selection")
    policy = data.get("input_policy")
    if policy is not None:
        required = {"answer_generation": False, "intro_generation": False,
                    "retrieval_policy": "always",
                    "history": "fixed_per_case_T5_only"}
        if not isinstance(policy, dict) or any(
                type(policy.get(key)) is not type(value) or policy[key] != value
                for key, value in required.items()):
            raise ValueError("Incompatible retrieval input policy")
        # Existing files describe the original room-filtered experiment. Runtime
        # scope is now a run option, and must not be inferred from this metadata.
        if policy.get("search_scope") not in ("gallery_and_room", "configurable"):
            raise ValueError("Incompatible dataset search-scope metadata")
    label_scope = judgment_scope(data)
    source = data.get("source_documents")
    if source is not None and (not isinstance(source, dict) or not _text(source.get("path"))
                               or not _hash(source.get("sha256"))
                               or type(source.get("count")) is not int or source["count"] < 1):
        raise ValueError("Invalid source document metadata")
    refs = data.get("references")
    if not isinstance(refs, dict) or len(refs) != data["corpus_count"]:
        raise ValueError("References must describe the complete frozen corpus")
    for key, ref in refs.items():
        if (not _text(key) or not isinstance(ref, dict) or ref.get("chunk_id") != key
                or not _text(ref.get("parent_doc_id")) or not _text(ref.get("title"))
                or ref.get("doc_type") not in ("exhibit", "background")
                or not _hash(ref.get("text_sha256")) or not _hash(ref.get("parent_text_sha256"))):
            raise ValueError("Invalid chunk reference")
        records, rooms = ref.get("record_ids"), ref.get("rooms")
        if (not isinstance(records, list) or not records or any(not _text(r) for r in records)
                or len(set(records)) != len(records)
                or not isinstance(rooms, list) or not rooms or any(not _room(r) for r in rooms)
                or len({(r["gallery"], r["room"]) for r in rooms}) != len(rooms)):
            raise ValueError("Invalid reference artwork IDs or rooms")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("Empty chunk dataset")
    seen, artworks, scenarios = set(), {}, {}
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("Case must be an object")
        for key in ("id", "scenario_id", "artwork_id", "title", "question"):
            if not _text(case.get(key)):
                raise ValueError(f"Invalid case field: {key}")
        if case["id"] in seen:
            raise ValueError("Duplicate case ID")
        seen.add(case["id"])
        if not _room(case.get("room")) or case.get("type") not in QUESTION_TYPES:
            raise ValueError("Invalid question type or room")
        context = (case["scenario_id"], case["title"], case["room"])
        if case["artwork_id"] in artworks and artworks[case["artwork_id"]] != context:
            raise ValueError("Artwork context changes across cases")
        if case["scenario_id"] in scenarios and scenarios[case["scenario_id"]] != case["artwork_id"]:
            raise ValueError("Scenario maps to multiple artworks")
        artworks[case["artwork_id"]], scenarios[case["scenario_id"]] = context, case["artwork_id"]
        _validate_chunk_case(case, refs, label_scope=label_scope)
    if "composition" in data:
        _validate_composition(data["composition"], cases)


def _validate_chunk_case(case: dict, refs: dict, *, label_scope: str = "room") -> None:
    if (case.get("annotation_unit", "chunk") != "chunk"
            or case.get("setup", []) != [] or case.get("precondition") is not None):
        raise ValueError("Chunk cases must use fixed inputs without generated prerequisites")
    history = case.get("history")
    if not isinstance(history, list) or bool(history) != (case["type"] == "T5"):
        raise ValueError("Only T5 requires nonempty fixed history")
    for message in history:
        if (not isinstance(message, dict) or set(message) != {"role", "content"}
                or message["role"] not in ("user", "assistant") or not _text(message["content"])):
            raise ValueError("Invalid fixed history message")
    qrels = case.get("qrels")
    if not isinstance(qrels, dict) or any(type(g) is not int or g not in (0, 1, 2) for g in qrels.values()):
        raise ValueError("Chunk qrels must contain integer grades 0, 1 or 2")
    scoped = (set(refs) if label_scope == "corpus" else
              {key for key, ref in refs.items() if case["room"] in ref["rooms"]})
    if set(qrels) != scoped:
        raise ValueError("Qrels must judge every chunk in the declared judgment scope, and no others")
    if case.get("judgment_scope", label_scope) != label_scope:
        raise ValueError("Case judgment scope differs from dataset policy")
    case["judgment_scope"] = label_scope
    exhibit = [ref for ref in refs.values() if ref["doc_type"] == "exhibit"
               and case["artwork_id"] in ref["record_ids"]]
    if not exhibit or any(ref["rooms"] != [case["room"]] for ref in exhibit):
        raise ValueError("Scenario artwork or room differs from reference metadata")
    groups = case.get("gold_groups")
    if not isinstance(groups, list):
        raise ValueError("Gold groups must be a list")
    direct = {key for key, grade in qrels.items() if grade == 2}
    labeled = set()
    for group in groups:
        if (not isinstance(group, dict) or not _text(group.get("fact"))
                or not isinstance(group.get("alternatives"), list) or not group["alternatives"]):
            raise ValueError("Invalid required evidence group")
        seen = set()
        for alternative in group["alternatives"]:
            if (not isinstance(alternative, list) or not alternative
                    or any(not _text(key) or key not in refs for key in alternative)
                    or len(set(alternative)) != len(alternative)):
                raise ValueError("Invalid evidence alternative")
            key = frozenset(alternative)
            if key in seen:
                raise ValueError("Duplicate evidence alternative")
            seen.add(key)
            labeled.update(alternative)
    if direct != labeled:
        raise ValueError("Direct qrels and required evidence groups disagree")
    minimum = case.get("minimum_required_chunks")
    if type(minimum) is not int or minimum != minimum_required_chunks(groups):
        raise ValueError("Minimum required chunks disagrees with AND/OR evidence")
    positive = case["type"] != "T6"
    if positive:
        if not direct or not groups or case.get("unanswerable_reason") is not None or case.get("alternative_scope") is not None:
            raise ValueError("T1-T5 require answerable facts without unsupported requests")
        if case["type"] == "T4" and minimum < 2:
            raise ValueError("T4 must require at least two distinct chunks")
    elif direct or groups or not _text(case.get("unanswerable_reason")) or not _text(case.get("alternative_scope")):
        raise ValueError("T6 requires no direct evidence and an explicit absence rationale")
    annotations = case.get("evidence_annotations")
    if not isinstance(annotations, list):
        raise ValueError("Evidence annotations must be a list")
    annotated, seen = set(), set()
    for annotation in annotations:
        if (not isinstance(annotation, dict) or not _text(annotation.get("chunk_id"))
                or annotation["chunk_id"] not in qrels or qrels[annotation["chunk_id"]] == 0
                or not _text(annotation.get("quote")) or not _text(annotation.get("reason"))):
            raise ValueError("Invalid positive evidence annotation")
        key = (annotation["chunk_id"], annotation["quote"])
        if key in seen:
            raise ValueError("Duplicate positive evidence annotation")
        seen.add(key)
        annotated.add(annotation["chunk_id"])
    if annotated != {key for key, grade in qrels.items() if grade > 0}:
        raise ValueError("Every positive judgment requires an evidence annotation")
    for key in ("retrieval_eligible", "all_evidence_eligible"):
        if key in case and (type(case[key]) is not bool or case[key] != positive):
            raise ValueError("Eligibility differs from the question type")
        case[key] = positive
    case["annotation_unit"] = "chunk"


def _validate_composition(composition: object, cases: list[dict]) -> None:
    if not isinstance(composition, dict):
        raise ValueError("Invalid dataset composition")
    artwork_counts = Counter(case["artwork_id"] for case in cases)
    type_counts = Counter(case["type"] for case in cases)
    cross_counts = Counter((case["artwork_id"], case["type"]) for case in cases)
    counts = {"artworks": len(artwork_counts), "total": len(cases),
              "primary_metric_cases": sum(c["type"] != "T6" for c in cases),
              "t6_cases": type_counts["T6"]}
    for key, actual in counts.items():
        if type(composition.get(key)) is not int or composition[key] != actual:
            raise ValueError("Declared composition disagrees with cases")
    for key, counter in (("cases_per_artwork", artwork_counts), ("cases_per_type_per_artwork", cross_counts)):
        value = composition.get(key)
        if type(value) is not int or value < 1 or set(counter.values()) != {value}:
            raise ValueError("Unequal per-artwork or per-type case counts")
    by_type = composition.get("by_type")
    if (not isinstance(by_type, dict) or set(by_type) != set(QUESTION_TYPES)
            or any(type(by_type[t]) is not int or by_type[t] != type_counts[t] for t in QUESTION_TYPES)
            or len(cross_counts) != len(artwork_counts) * len(QUESTION_TYPES)):
        raise ValueError("Declared question types disagree with cases")


def load_corpus(path: str | Path, dataset: dict) -> dict:
    """Check the frozen local corpus; this function never accesses Qdrant or APIs."""
    if dataset.get("schema_version") != CHUNK_SCHEMA:
        return _load_legacy_corpus(path, dataset)
    raw = Path(path).read_bytes()
    if digest(raw) != dataset["corpus_sha256"]:
        raise ValueError("Corpus hash differs from evaluation labels")
    rows = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
    corpus = {row["chunk_id"]: row for row in rows}
    if len(rows) != len(corpus) or len(rows) != dataset["corpus_count"] or set(corpus) != set(dataset["references"]):
        raise ValueError("Corpus count or reference IDs disagree")
    for key, ref in dataset["references"].items():
        row = corpus[key]
        if (row["parent_doc_id"] != ref["parent_doc_id"] or digest(row["text"]) != ref["text_sha256"]
                or row["title"] != ref["title"] or row["doc_type"] != ref["doc_type"]
                or row["metadata"]["record_ids"] != ref["record_ids"] or row["metadata"]["rooms"] != ref["rooms"]
                or row["provenance"]["text_hash"] != ref["parent_text_sha256"]):
            raise ValueError("Chunk content or source metadata differs from references")
    for case in dataset["cases"]:
        for annotation in case["evidence_annotations"]:
            if annotation["quote"] not in corpus[annotation["chunk_id"]]["text"]:
                raise ValueError("Evidence quotation is absent from the annotated chunk")
    source = dataset.get("source_documents")
    if source is not None:
        source_raw = Path(source["path"]).read_bytes()
        if digest(source_raw) != source["sha256"] or len(source_raw.decode().splitlines()) != source["count"]:
            raise ValueError("Source documents differ from the frozen dataset")
    return corpus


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


def _load_legacy_cases(path: str | Path) -> dict:
    """
    시나리오의 필드·근거·관련도·선행 순서·전제 검사 규칙을 검증합니다.
    원본 평가 파일의 해시를 sha256에 추가해 반환하며, 실제 KB 대조는 load_corpus에 맡깁니다.
    """
    data = read_json(path)

    version = data.get("schema_version")
    if version != "gta-evaluation-cases-v1":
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


def _load_legacy_corpus(path: str | Path, dataset: dict) -> dict:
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
