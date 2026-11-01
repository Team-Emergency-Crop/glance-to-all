"""S5 임베딩과 작품 검색: S3 정사각 크롭 → DINOv2 ONNX(OpenCV DNN) → L2 정규화 벡터 → DB 내적 검색.

전처리는 학습 쪽(pipelines/vision-training embed.py)과 같다.
크롭을 input_size로 INTER_LINEAR 축소 → RGB 0~1 → ImageNet 평균·표준편차 정규화. 출력은 이미 L2 정규화돼 있다.
DB는 작품 하나에 벡터 여러 개(박물관 사진·현장 사진)이고, 작품 점수는 그 작품 벡터들과의 최고 코사인 유사도다.
벡터가 수백 개라 numpy 내적으로 전부 비교한다(FAISS IndexFlatIP와 같은 계산).
작품 판정(RECOGNIZED·UNCERTAIN·UNKNOWN 기준값)은 S6에서 정한다.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from glance_vision.embedding.config import EmbeddingConfig


@dataclass(frozen=True)
class Match:
    """작품 키와 그 작품 DB 벡터 중 최고 코사인 유사도."""

    artwork_key: str
    score: float

    def as_dict(self) -> dict:
        return {"artwork_key": self.artwork_key, "score": round(self.score, 4)}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def preprocess(crop: np.ndarray, size: int, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    """BGR 정사각 크롭 → 1×3×size×size float32."""
    rgb = cv2.cvtColor(cv2.resize(crop, (size, size), interpolation=cv2.INTER_LINEAR), cv2.COLOR_BGR2RGB)
    return ((rgb.astype(np.float32) / 255 - mean) / std).transpose(2, 0, 1)[None]


def rank_artworks(vector: np.ndarray, gallery: np.ndarray, keys: np.ndarray, artwork_keys: list[str]) -> list[Match]:
    """작품별 최고 유사도 내림차순."""
    sims = gallery @ vector
    scores = [(key, float(sims[keys == key].max())) for key in artwork_keys]
    return [Match(key, score) for key, score in sorted(scores, key=lambda item: -item[1])]


class ArtworkEmbedder:
    """export 폴더의 manifest로 입력 규격을 읽고, 모델·DB 파일을 sha256으로 확인한다."""

    def __init__(self, config: EmbeddingConfig):
        root = Path(config.model_dir)
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"임베딩 manifest가 없습니다: {manifest_path}")
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        model, gallery = self.manifest["model"], self.manifest["gallery"]
        model_path, vectors_path = root / model["file"], root / gallery["vectors"]
        for path in (model_path, vectors_path, root / gallery["rows"]):
            if not path.is_file():
                raise FileNotFoundError(f"임베딩 파일이 없습니다: {path}")
        if config.verify_sha256:
            for path, expected in ((model_path, model["sha256"]), (vectors_path, gallery["sha256"])):
                if _sha256(path) != expected:
                    raise ValueError(f"sha256이 manifest와 다릅니다: {path}")
        self.size = int(model["input"]["shape"][-1])
        self.mean = np.float32(model["input"]["mean"])
        self.std = np.float32(model["input"]["std"])
        self.gallery = np.load(vectors_path).astype(np.float32)
        rows = json.loads((root / gallery["rows"]).read_text(encoding="utf-8"))
        if len(rows) != len(self.gallery) or self.gallery.shape[1] != model["dim"]:
            raise ValueError("gallery.npy와 gallery.json·manifest 크기가 맞지 않습니다.")
        self.keys = np.array([row["artwork_key"] for row in rows])
        self.artwork_keys = sorted(set(self.keys))
        self.top_k = config.top_k
        self.net = cv2.dnn.readNetFromONNX(str(model_path))

    @property
    def name(self) -> str:
        return self.manifest["name"]

    def embed(self, crop: np.ndarray) -> np.ndarray:
        """BGR 정사각 크롭 → L2 정규화 벡터(dim,)."""
        self.net.setInput(preprocess(crop, self.size, self.mean, self.std))
        return self.net.forward().reshape(-1)

    def search(self, crop: np.ndarray) -> list[Match]:
        """크롭 → 작품별 최고 유사도 상위 top_k."""
        return rank_artworks(self.embed(crop), self.gallery, self.keys, self.artwork_keys)[: self.top_k]
