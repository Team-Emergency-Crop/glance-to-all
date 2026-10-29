import unittest
from pathlib import Path

import cv2
import numpy as np

from glance_vision.quality import (
    QualityConfig,
    QualityGate,
    decode_jpeg,
    load_quality_config,
)
from glance_vision.quality.config import config_from_dict

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s1_quality.yaml"


def textured(seed=0, shape=(240, 320)):
    rng = np.random.default_rng(seed)
    gray = cv2.GaussianBlur(rng.integers(0, 255, shape, dtype=np.uint8), (0, 0), 2)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


class QualityGateTest(unittest.TestCase):
    def test_no_evidence_means_moving_with_source_none(self):
        quality = QualityGate().evaluate(textured(), 0)
        self.assertEqual((quality.motion_state, quality.motion_source), ("MOVING", "none"))
        self.assertIsNone(quality.gyro_rms)
        self.assertEqual(quality.crop_roi.as_xywh(), (80, 60, 160, 120))
        self.assertEqual((quality.frame_width, quality.frame_height), (320, 240))

    def test_gyro_is_preferred_when_fresh(self):
        gate = QualityGate()
        image = textured()
        for t in range(0, 600, 10):  # 정지 자이로
            gate.push_gyro(t, 0.0)
        quality = gate.evaluate(image, 600)
        self.assertEqual((quality.motion_state, quality.motion_source), ("STILL", "gyro"))
        self.assertAlmostEqual(quality.gyro_rms, 0.0)
        # 영상이 정적이어도 자이로가 큰 값이면 MOVING
        for t in range(610, 800, 10):
            gate.push_gyro(t, 1.0)
        self.assertEqual(gate.evaluate(image, 800).motion_state, "MOVING")

    def test_stale_gyro_falls_back_to_image(self):
        gate = QualityGate()
        image = textured()
        gate.push_gyro(0, 0.0)
        states = [gate.evaluate(image, t).motion_source for t in (2000, 2200, 2400)]
        self.assertEqual(states, ["none", "image", "image"])

    def test_image_backup_detects_still_then_moving(self):
        gate = QualityGate()
        image = textured()
        last = None
        for index in range(10):
            last = gate.evaluate(image, index * 200.0)
        self.assertEqual((last.motion_state, last.motion_source), ("STILL", "image"))
        self.assertGreater(last.image_response, 0.5)
        moving = None
        for index in range(10, 14):
            moving = gate.evaluate(np.roll(image, 12 * (index - 9), axis=1), index * 200.0)
        self.assertEqual(moving.motion_state, "MOVING")

    def test_featureless_noisy_scene_is_not_trusted_as_still(self):
        # 질감 없는 벽처럼 프레임 사이 상관이 센서 노이즈뿐이면 phaseCorrelate 신뢰도가 낮아 이동으로 본다.
        gate = QualityGate()
        rng = np.random.default_rng(0)
        results = []
        for t in range(10):
            noise = rng.integers(-2, 3, (240, 320, 3))
            frame = (np.full((240, 320, 3), 200) + noise).clip(0, 255).astype(np.uint8)
            results.append(gate.evaluate(frame, t * 200.0))
        self.assertEqual(results[-1].motion_state, "MOVING")

    def test_rejects_bad_images(self):
        gate = QualityGate()
        with self.assertRaises(ValueError):
            gate.evaluate(np.zeros((10, 10), np.uint8), 0)
        with self.assertRaises(ValueError):
            gate.evaluate(np.zeros((10, 10, 3), np.float32), 0)

    def test_jpeg_roundtrip(self):
        image = textured()
        ok, buffer = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        decoded = decode_jpeg(buffer.tobytes())
        self.assertEqual(decoded.shape, image.shape)
        self.assertGreater(QualityGate().evaluate_jpeg(buffer.tobytes(), 0).sharpness, 0)
        with self.assertRaises(ValueError):
            decode_jpeg(b"not a jpeg")


class ConfigTest(unittest.TestCase):
    def test_default_yaml_equals_defaults(self):
        self.assertEqual(load_quality_config(CONFIG_PATH), QualityConfig())
        self.assertEqual(load_quality_config(None), QualityConfig())

    def test_partial_override_keeps_other_values(self):
        config = config_from_dict({"gyro": {"threshold": 0.1}, "roi_fraction": 0.4})
        self.assertEqual(config.gyro.threshold, 0.1)
        self.assertEqual(config.gyro.still_hold_ms, 300.0)
        self.assertEqual(config.roi_fraction, 0.4)

    def test_unknown_keys_and_bad_values_are_errors(self):
        with self.assertRaises(ValueError):
            config_from_dict({"gyr0": {}})
        with self.assertRaises(ValueError):
            config_from_dict({"gyro": {"treshold": 1}})
        with self.assertRaises(ValueError):
            config_from_dict({"gyro": {"threshold": -1}})
        with self.assertRaises(ValueError):
            config_from_dict({"roi_fraction": 2})


if __name__ == "__main__":
    unittest.main()
