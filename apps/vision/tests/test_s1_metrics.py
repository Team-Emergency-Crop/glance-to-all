import json
import unittest
from pathlib import Path

import cv2
import numpy as np

from glance_vision.quality.metrics import (
    center_roi,
    compute_frame_metrics,
    estimate_blur_px,
    glare_factor,
)

VECTORS = json.loads((Path(__file__).parent / "data" / "web_parity_vectors.json").read_text(encoding="utf-8"))


def rgba_to_bgr(case: dict) -> np.ndarray:
    rgba = np.array(case["rgba"], dtype=np.uint8).reshape(case["height"], case["width"], 4)
    return np.ascontiguousarray(rgba[..., [2, 1, 0]])


class WebParityTest(unittest.TestCase):
    def test_metrics_match_web_implementation(self):
        for case in VECTORS["frames"]:
            with self.subTest(case["name"]):
                metrics = compute_frame_metrics(rgba_to_bgr(case))
                self.assertAlmostEqual(metrics.sharpness, case["expected"]["sharpness"], places=6)
                self.assertAlmostEqual(metrics.sat_ratio, case["expected"]["satRatio"], places=9)
                self.assertAlmostEqual(metrics.brightness, case["expected"]["brightness"], places=9)


class MetricsTest(unittest.TestCase):
    def test_flat_image_has_zero_sharpness(self):
        image = np.full((20, 20, 3), 128, np.uint8)
        metrics = compute_frame_metrics(image)
        self.assertEqual(metrics.sharpness, 0.0)
        self.assertAlmostEqual(metrics.brightness, 128.0)
        self.assertEqual(metrics.sat_ratio, 0.0)

    def test_blur_lowers_sharpness(self):
        rng = np.random.default_rng(1)
        sharp = rng.integers(0, 255, (64, 64, 3), dtype=np.uint8)
        blurred = cv2.GaussianBlur(sharp, (9, 9), 3)
        self.assertGreater(compute_frame_metrics(sharp).sharpness, 5 * compute_frame_metrics(blurred).sharpness)

    def test_saturation_ratio(self):
        image = np.zeros((10, 10, 3), np.uint8)
        image[:5] = 255
        self.assertAlmostEqual(compute_frame_metrics(image).sat_ratio, 0.5)

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            compute_frame_metrics(np.zeros((2, 2, 3), np.uint8))
        with self.assertRaises(ValueError):
            compute_frame_metrics(np.zeros((10, 10), np.uint8))

    def test_center_roi(self):
        roi = center_roi(1920, 1080, 0.5)
        self.assertEqual(roi.as_xywh(), (480, 270, 960, 540))
        self.assertEqual(center_roi(5, 5, 1.0).as_xywh(), (0, 0, 5, 5))
        with self.assertRaises(ValueError):
            center_roi(100, 100, 0)
        with self.assertRaises(ValueError):
            center_roi(0, 100, 0.5)

    def test_glare_factor(self):
        self.assertEqual(glare_factor(0.0), 1.0)
        self.assertEqual(glare_factor(0.5), 0.0)
        self.assertAlmostEqual(glare_factor(0.135), 0.5)
        with self.assertRaises(ValueError):
            glare_factor(0.1, start=0.3, end=0.2)

    def test_blur_px_estimate(self):
        self.assertAlmostEqual(estimate_blur_px(0.5, 0.01, 1500), 7.5)
        with self.assertRaises(ValueError):
            estimate_blur_px(0.5, 0.01, 0)


if __name__ == "__main__":
    unittest.main()
