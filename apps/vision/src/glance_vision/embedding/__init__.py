"""S5 임베딩·작품 검색: S3 크롭을 DINOv2 ONNX로 벡터화하고 작품 DB와 코사인 유사도로 비교한다."""

from glance_vision.embedding.config import EmbeddingConfig, load_embedding_config
from glance_vision.embedding.embedder import ArtworkEmbedder, Match, preprocess, rank_artworks

__all__ = [
    "ArtworkEmbedder",
    "EmbeddingConfig",
    "Match",
    "load_embedding_config",
    "preprocess",
    "rank_artworks",
]
