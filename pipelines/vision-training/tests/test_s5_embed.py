import unittest

import numpy as np
import yaml

from vision_training.embed import DEFAULT_CONFIG, augment, crop_square, pick_target, rank_groups, square_box


class CropTest(unittest.TestCase):
    def test_same_square_crop_as_runtime(self):
        # apps/vision targeting.square_crop_box와 같은 값(test_s3_targeting과 같은 예)
        self.assertEqual(square_box((400, 100, 500, 400), 0.1), (270, 70, 630, 430))
        crop = crop_square(np.zeros((540, 960, 3), np.uint8), (-10, -20, 90, 80), 114)
        self.assertEqual(tuple(crop[0, 0]), (114, 114, 114))

    def test_pick_target_prefers_centered_box(self):
        side, middle = (800, 200, 950, 400, 0.99), (430, 200, 530, 400, 0.5)
        self.assertEqual(pick_target([side, middle], 960, 540, 0.1, 0.02), middle)
        self.assertIsNone(pick_target([side], 960, 540, 0.1, 0.02, min_score=0.1))


class AugmentTest(unittest.TestCase):
    def test_returns_square_crop_and_is_seeded(self):
        config = yaml.safe_load(DEFAULT_CONFIG.read_text())
        image = np.random.default_rng(0).integers(0, 255, (400, 600, 3), dtype=np.uint8)
        a = augment(image, (200, 100, 400, 300), config["crop"], config["augment"], np.random.default_rng(1))
        b = augment(image, (200, 100, 400, 300), config["crop"], config["augment"], np.random.default_rng(1))
        self.assertEqual(a.shape[0], a.shape[1])
        self.assertTrue(np.array_equal(a, b))


class RankTest(unittest.TestCase):
    def test_group_without_vectors_never_ranks_first(self):
        per_group, order = rank_groups(np.float32([[0, 1]]), np.float32([[1, 0]]), np.array(["art_01"]),
                                       ["art_01", "art_02"])
        self.assertEqual(order[0, 0], 0)
        self.assertEqual(per_group[0, 1], -1.0)


if __name__ == "__main__":
    unittest.main()
