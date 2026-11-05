"""Core가 RAG에 전달하는 작품 카탈로그.

정본은 apps/vision/config/artworks.yaml(2026-11-02 확정, docs/vision-s6-decision.md)이다.
Vision이 돌려주는 ArtworkRef.artwork_id가 곧 KB의 record_id이므로 키와 값을 같게 둔다.
760_50000, 760_50001은 배경 자료가 추가되어 Qdrant에 반영되었으므로(#70) 다른 작품과
같이 카탈로그에 포함한다. 카탈로그를 바꾸면 양쪽을 함께 갱신한다.
"""

CATALOG_ARTWORK_IDS = (
    "760_85", "760_27001", "760_27002", "760_27003", "760_27092", "760_29938",
    "756_29590", "756_27555", "756_27554", "759_29428", "759_29677", "759_27635",
    "759_17011", "759_29429", "759_29229", "760_50000", "760_50001",
)

ARTWORK_TO_RECORD_IDS = {artwork_id: (artwork_id,) for artwork_id in CATALOG_ARTWORK_IDS}
