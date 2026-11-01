import math
import unittest
from pathlib import Path

import numpy as np

from glance_vision.detection import Detection
from glance_vision.targeting import (
    TargetingConfig,
    centrality,
    crop_square,
    load_targeting_config,
    select_target,
    size_weight,
    square_crop_box,
)
from glance_vision.targeting.config import config_from_dict

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s3_targeting.yaml"
W, H = 960, 540


def box(cx, cy, w, h, conf=0.9):
    """화면 비율 좌표(0~1)로 박스를 만든다."""
    return Detection((cx - w / 2) * W, (cy - h / 2) * H, (cx + w / 2) * W, (cy + h / 2) * H, conf)


class ScoreTest(unittest.TestCase):
    def test_centrality_is_gaussian_on_normalized_distance(self):
        self.assertAlmostEqual(centrality(box(0.5, 0.5, 0.2, 0.2), W, H, 0.1), 1.0)
        self.assertAlmostEqual(centrality(box(0.6, 0.5, 0.2, 0.2), W, H, 0.1), math.exp(-0.5))

    def test_size_weight_saturates(self):
        self.assertAlmostEqual(size_weight(box(0.5, 0.5, 0.1, 0.1), W, H, 0.02), 0.5)
        self.assertEqual(size_weight(box(0.5, 0.5, 0.5, 0.5), W, H, 0.02), 1.0)


class SelectTest(unittest.TestCase):
    config = TargetingConfig(center_sigma=0.1, size_full=0.02, min_score=0.1)

    def test_centered_object_beats_more_confident_side_object(self):
        side, middle = box(0.85, 0.5, 0.2, 0.4, 0.99), box(0.52, 0.5, 0.15, 0.4, 0.5)
        result = select_target([side, middle], W, H, self.config)
        self.assertIs(result.target.detection, middle)
        self.assertEqual([c.detection for c in result.candidates], [middle, side])

    def test_far_object_alone_is_no_target(self):
        # 폰 확인 #11: 화면 왼쪽 끝(x 0.20)의 큰 박스 하나는 겨눈 물체로 보지 않는다.
        result = select_target([box(0.2, 0.5, 0.4, 1.0, 0.87)], W, H, self.config)
        self.assertIsNone(result.target)
        self.assertIsNone(result.crop_box)
        self.assertEqual(len(result.candidates), 1)

    def test_no_detection(self):
        self.assertIsNone(select_target([], W, H, self.config).target)


class CropTest(unittest.TestCase):
    def test_square_box_keeps_center_and_adds_margin(self):
        x1, y1, x2, y2 = square_crop_box(Detection(400, 100, 500, 400, 0.9), 0.1)
        self.assertEqual((x2 - x1, y2 - y1), (360, 360))
        self.assertEqual(((x1 + x2) / 2, (y1 + y2) / 2), (450, 250))

    def test_crop_pads_outside_image(self):
        image = np.zeros((H, W, 3), np.uint8)
        crop = crop_square(image, (-10, -20, 90, 80), 114)
        self.assertEqual(crop.shape, (100, 100, 3))
        self.assertEqual(tuple(crop[0, 0]), (114, 114, 114))
        self.assertEqual(tuple(crop[50, 50]), (0, 0, 0))


class ConfigTest(unittest.TestCase):
    def test_yaml_values(self):
        config = load_targeting_config(CONFIG_PATH)
        self.assertEqual((config.center_sigma, config.min_score), (0.1, 0.1))

    def test_rejects_unknown_key_and_bad_value(self):
        with self.assertRaises(ValueError):
            config_from_dict({"sigma": 0.1})
        with self.assertRaises(ValueError):
            config_from_dict({"center_sigma": 0})


if __name__ == "__main__":
    unittest.main()
