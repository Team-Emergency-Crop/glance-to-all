import os
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from glance_vision.embedding import ArtworkEmbedder, load_embedding_config, preprocess, rank_artworks
from glance_vision.embedding.config import APP_ROOT, MODEL_DIR_ENV, config_from_dict

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s5_embedding.yaml"
MEAN, STD = np.float32([0.485, 0.456, 0.406]), np.float32([0.229, 0.224, 0.225])


class PreprocessTest(unittest.TestCase):
    def test_resizes_square_crop_and_normalizes_rgb(self):
        crop = np.zeros((300, 300, 3), np.uint8)
        crop[..., 2] = 255  # BGR의 R 채널
        x = preprocess(crop, 224, MEAN, STD)
        self.assertEqual(x.shape, (1, 3, 224, 224))
        self.assertAlmostEqual(float(x[0, 0, 0, 0]), (1 - 0.485) / 0.229, places=4)
        self.assertAlmostEqual(float(x[0, 2, 0, 0]), (0 - 0.406) / 0.225, places=4)


class RankTest(unittest.TestCase):
    def test_artwork_score_is_best_of_its_vectors(self):
        gallery = np.float32([[1, 0], [0.6, 0.8], [0, 1]])
        keys = np.array(["art_01", "art_02", "art_02"])
        matches = rank_artworks(np.float32([0, 1]), gallery, keys, ["art_01", "art_02"])
        self.assertEqual([m.artwork_key for m in matches], ["art_02", "art_01"])
        self.assertAlmostEqual(matches[0].score, 1.0)
        self.assertAlmostEqual(matches[1].score, 0.0)


class ConfigTest(unittest.TestCase):
    def test_yaml_resolves_relative_dir(self):
        with mock.patch.dict(os.environ, {MODEL_DIR_ENV: ""}):
            config = load_embedding_config(CONFIG_PATH)
        self.assertTrue(Path(config.model_dir).is_relative_to(APP_ROOT))
        self.assertEqual(config.top_k, 5)

    def test_env_overrides_yaml_model_dir(self):
        with mock.patch.dict(os.environ, {MODEL_DIR_ENV: "/models/embedding"}):
            config = load_embedding_config(CONFIG_PATH)
        self.assertEqual((config.model_dir, config.top_k), ("/models/embedding", 5))

    def test_rejects_unknown_key_and_bad_value(self):
        with self.assertRaises(ValueError):
            config_from_dict({"model_dir": "x", "k": 1})
        with self.assertRaises(ValueError):
            config_from_dict({"model_dir": "x", "top_k": 0})

    def test_missing_model_dir_raises(self):
        with self.assertRaises(FileNotFoundError):
            ArtworkEmbedder(config_from_dict({"model_dir": str(APP_ROOT / "missing")}))


@unittest.skipUnless(Path(load_embedding_config(CONFIG_PATH).model_dir, "manifest.json").is_file(),
                     "임베딩 모델이 data/artifacts에 없음")
class ModelTest(unittest.TestCase):
    def test_embedding_is_unit_vector_and_search_returns_top_k(self):
        embedder = ArtworkEmbedder(load_embedding_config(CONFIG_PATH))
        crop = np.random.default_rng(0).integers(0, 255, (200, 200, 3), dtype=np.uint8)
        self.assertAlmostEqual(float(np.linalg.norm(embedder.embed(crop))), 1.0, places=4)
        matches = embedder.search(crop)
        self.assertEqual(len(matches), 5)
        self.assertEqual(matches, sorted(matches, key=lambda m: -m.score))


if __name__ == "__main__":
    unittest.main()
