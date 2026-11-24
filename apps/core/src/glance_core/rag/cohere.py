"""실험실과 후보 재생 평가가 공유하는 Cohere Rerank 요청·순위 계약."""

URL = "https://api.cohere.com/v2/rerank"
DEFAULT_MODEL = "rerank-v5.0-fast"


def request_body(model: str, query: str, documents: list[str]) -> dict:
    return {"model": model, "query": query, "documents": documents, "top_n": len(documents)}


def result_order(response: dict, count: int) -> list[int]:
    rows = response.get("results") if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError("Cohere 반환 결과 개수가 입력 후보 수와 다릅니다.")
    indices = [row.get("index") if isinstance(row, dict) else None for row in rows]
    if any(type(i) is not int for i in indices) or sorted(indices) != list(range(count)):
        raise ValueError("Cohere 반환 인덱스가 입력 후보와 일대일로 대응하지 않습니다.")
    return indices
