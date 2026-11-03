import os
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from glance_vision.detection import (
    ArtifactDetector,
    Detection,
    Letterbox,
    closest_to_center,
    decode_output,
    letterbox,
    load_detection_config,
)
from glance_vision.detection.config import APP_ROOT, MODEL_ENV, config_from_dict

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "s2_detection.yaml"


def output_of(*candidates):
    """(cx, cy, w, h, score) 후보들 → [1, 5, N] 모델 출력."""
    return np.array(candidates, dtype=np.float32).T[None]


class LetterboxTest(unittest.TestCase):
    def test_landscape_960x540_is_scaled_and_padded_vertically(self):
        canvas, box = letterbox(np.zeros((540, 960, 3), np.uint8), 640)
        self.assertEqual(canvas.shape, (640, 640, 3))
        self.assertEqual(box, Letterbox(640 / 960, 0, 140))
        self.assertEqual(tuple(canvas[0, 0]), (114, 114, 114))
        self.assertEqual(tuple(canvas[320, 320]), (0, 0, 0))

    def test_portrait_is_padded_horizontally(self):
        _, box = letterbox(np.zeros((960, 720, 3), np.uint8), 640)
        self.assertEqual((box.pad_x, box.pad_y), (80, 0))


class DecodeTest(unittest.TestCase):
    box = Letterbox(640 / 960, 0, 140)

    def test_conf_filter_nms_and_original_coordinates(self):
        detections = decode_output(output_of(
            (320, 320, 200, 100, 0.9),   # 남김
            (322, 321, 200, 100, 0.8),   # 위와 거의 같은 박스 → NMS로 제거
            (100, 200, 40, 40, 0.5),     # 남김
            (500, 400, 40, 40, 0.1),     # conf 미달
        ), self.box, 960, 540, conf=0.25, nms_iou=0.7)
        self.assertEqual([round(d.conf, 2) for d in detections], [0.9, 0.5])
        first = detections[0]
        self.assertAlmostEqual(first.x1, 330.0, places=3)  # (320 - 100) / (2/3)
        self.assertAlmostEqual(first.y1, 195.0, places=3)  # (320 - 50 - 140) / (2/3)
        self.assertAlmostEqual(first.x2, 630.0, places=3)
        self.assertAlmostEqual(first.y2, 345.0, places=3)

    def test_boxes_are_clipped_to_image(self):
        (detection,) = decode_output(output_of((10, 150, 60, 40, 0.6)), self.box, 960, 540, 0.25, 0.7)
        self.assertEqual((detection.x1, detection.y1), (0.0, 0.0))

    def test_no_candidate_above_conf(self):
        self.assertEqual(decode_output(output_of((320, 320, 50, 50, 0.2)), self.box, 960, 540, 0.25, 0.7), [])


class CenterTest(unittest.TestCase):
    def test_closest_to_center_ignores_confidence(self):
        side = Detection(0, 0, 100, 100, 0.99)
        middle = Detection(400, 200, 560, 340, 0.3)
        self.assertIs(closest_to_center([side, middle], 960, 540), middle)
        self.assertIsNone(closest_to_center([], 960, 540))


class ConfigTest(unittest.TestCase):
    def test_relative_model_path_is_app_root_based(self):
        with mock.patch.dict(os.environ, {MODEL_ENV: ""}):
            config = load_detection_config(CONFIG_PATH)
        self.assertTrue(Path(config.model).is_relative_to(APP_ROOT))
        self.assertIsNone(config.conf)

    def test_env_overrides_yaml_model(self):
        with mock.patch.dict(os.environ, {MODEL_ENV: "/models/det/artifact_det.onnx"}):
            self.assertEqual(load_detection_config(CONFIG_PATH).model, "/models/det/artifact_det.onnx")
        with mock.patch.dict(os.environ, {MODEL_ENV: "models/det.onnx"}):
            self.assertEqual(load_detection_config(CONFIG_PATH).model, str(APP_ROOT / "models/det.onnx"))

    def test_rejects_unknown_key_and_bad_threshold(self):
        with self.assertRaises(ValueError):
            config_from_dict({"model": "m.onnx", "confidence": 0.3})
        with self.assertRaises(ValueError):
            config_from_dict({"model": "m.onnx", "conf": 1.5})


@unittest.skipUnless(Path(load_detection_config(CONFIG_PATH).model).is_file(), "검출 모델이 없음 (Git 밖 data/artifacts)")
class ModelTest(unittest.TestCase):
    def test_loads_with_manifest_and_runs(self):
        detector = ArtifactDetector(load_detection_config(CONFIG_PATH))
        self.assertEqual((detector.size, detector.conf, detector.nms_iou), (640, 0.25, 0.7))
        self.assertEqual(detector.detect(np.full((540, 960, 3), 128, np.uint8)), [])


if __name__ == "__main__":
    unittest.main()
