import json
import unittest
from pathlib import Path

import cv2
import numpy as np

from glance_vision.quality.motion import (
    ImageMotionEstimator,
    MotionGate,
    MotionGateOptions,
    rotation_magnitude,
)

VECTORS = json.loads((Path(__file__).parent / "data" / "web_parity_vectors.json").read_text(encoding="utf-8"))


class MotionGateParityTest(unittest.TestCase):
    def test_sequence_matches_web_implementation(self):
        gate = MotionGate(MotionGateOptions(**VECTORS["motion"]["options"]))
        for step in VECTORS["motion"]["sequence"]:
            state = gate.push(step["t"], step["magnitude"])
            self.assertEqual(state, step["state"], step)
            self.assertAlmostEqual(gate.rms, step["rms"], places=9)


class MotionGateTest(unittest.TestCase):
    def test_starts_moving_and_becomes_still_after_hold(self):
        gate = MotionGate(MotionGateOptions(0.05, 300, 200))
        self.assertEqual(gate.state, "MOVING")
        self.assertEqual(gate.push(0, 0.0), "MOVING")
        self.assertEqual(gate.push(200, 0.0), "MOVING")
        self.assertEqual(gate.push(300, 0.0), "STILL")

    def test_exceeding_threshold_moves_immediately_and_resets_hold(self):
        gate = MotionGate(MotionGateOptions(0.05, 300, 200))
        for t in range(0, 400, 50):
            gate.push(t, 0.0)
        self.assertEqual(gate.state, "STILL")
        self.assertEqual(gate.push(400, 1.0), "MOVING")
        self.assertEqual(gate.push(700, 0.0), "MOVING")  # 창에 큰 값이 남아 있는 동안
        for t in range(750, 1500, 50):
            gate.push(t, 0.0)
        self.assertEqual(gate.state, "STILL")

    def test_value_equal_to_threshold_is_still_candidate(self):
        gate = MotionGate(MotionGateOptions(0.05, 0, 200))
        self.assertEqual(gate.push(0, 0.05), "STILL")

    def test_gap_resets_samples_and_still_hold(self):
        # 창을 길게 잡아도 1초 넘는 공백 뒤에는 이전 샘플이 남지 않는다.
        gate = MotionGate(MotionGateOptions(0.05, 0, 5000))
        gate.push(0, 0.0)
        gate.push(2000, 1.0)
        self.assertAlmostEqual(gate.rms, 1.0)
        self.assertEqual(gate.state, "MOVING")
        # 정지 유지 시간도 공백 뒤에는 처음부터 다시 센다.
        gate = MotionGate(MotionGateOptions(0.05, 300, 200))
        for t in (0, 100, 200, 300):
            gate.push(t, 0.0)
        self.assertEqual(gate.state, "STILL")
        self.assertEqual(gate.push(2000, 0.0), "MOVING")

    def test_ignores_out_of_order_and_duplicates(self):
        gate = MotionGate()
        gate.push(100, 0.0)
        gate.push(100, 9.0)
        gate.push(50, 9.0)
        self.assertEqual(gate.rms, 0.0)

    def test_rejects_invalid_samples_and_options(self):
        gate = MotionGate()
        for time_ms, magnitude in [(float("nan"), 0.0), (0.0, -1.0), (0.0, float("inf"))]:
            with self.assertRaises(ValueError):
                gate.push(time_ms, magnitude)
        with self.assertRaises(ValueError):
            MotionGate(MotionGateOptions(threshold=0))
        with self.assertRaises(ValueError):
            gate.configure(MotionGateOptions(window_ms=0))

    def test_rotation_magnitude(self):
        self.assertAlmostEqual(rotation_magnitude(3, 4, 0), 5.0)
        self.assertIsNone(rotation_magnitude(None, 1, 1))
        self.assertIsNone(rotation_magnitude(float("nan"), 1, 1))


class ImageMotionEstimatorTest(unittest.TestCase):
    @staticmethod
    def textured(seed=0):
        rng = np.random.default_rng(seed)
        base = rng.integers(0, 255, (120, 160), dtype=np.uint8)
        base = cv2.GaussianBlur(base, (0, 0), 2)
        return cv2.cvtColor(base, cv2.COLOR_GRAY2BGR)

    def test_first_frame_returns_none_and_static_scene_is_near_zero(self):
        estimator = ImageMotionEstimator()
        image = self.textured()
        self.assertIsNone(estimator.update(image, 0))
        motion = estimator.update(image, 200)
        self.assertIsNotNone(motion)
        self.assertLess(motion.speed, 0.01)
        self.assertGreater(motion.response, 0.5)

    def test_shifted_scene_has_larger_speed(self):
        estimator = ImageMotionEstimator()
        image = self.textured()
        shifted = np.roll(image, 6, axis=1)
        estimator.update(image, 0)
        still = estimator.update(image, 200)
        moved = estimator.update(shifted, 400)
        self.assertGreater(moved.speed, 10 * max(still.speed, 1e-3))
        self.assertGreater(moved.shift_px, 1.0)

    def test_time_must_increase_and_resolution_change_restarts(self):
        estimator = ImageMotionEstimator()
        image = self.textured()
        estimator.update(image, 100)
        self.assertIsNone(estimator.update(image, 100))
        self.assertIsNone(estimator.update(cv2.resize(image, (320, 90)), 300))


if __name__ == "__main__":
    unittest.main()
