"""S2 데이터 준비(분할·프레임 선택) 단위 테스트. 원본 영상 없이 돈다."""

import unicodedata
import unittest

import numpy as np

from vision_training.autolabel import filter_boxes, yolo_line
from vision_training.extract import scaled_size, select_frames, sharpness_of
from vision_training.inventory import group_key
from vision_training.labelstudio import annotation_to_lines, spread_pick
from vision_training.split import plan_split
from vision_training.train import center_box, iou, score_images


def video(group, name, duration):
    return {"group": group, "kind": "video", "path": f"{group}/{name}", "duration_s": str(duration)}


def photo(group, name):
    return {"group": group, "kind": "photo", "path": f"{group}/{name}", "duration_s": ""}


class GroupKeyTest(unittest.TestCase):
    def test_folder_names(self):
        self.assertEqual(group_key("작품3"), "art_03")
        self.assertEqual(group_key(unicodedata.normalize("NFD", "작품17")), "art_17")
        self.assertEqual(group_key(unicodedata.normalize("NFD", "Trash 값")), "trash")
        with self.assertRaises(ValueError):
            group_key("기타")


class SplitTest(unittest.TestCase):
    def test_last_video_is_test_and_tail_is_val(self):
        rows = [video("art_01", "b.mp4", 50), video("art_01", "a.mp4", 100), photo("art_01", "p.jpg")]
        plan = plan_split(rows, val_tail=0.2, gap_s=2.0)
        by_split = {(p["split"], p["path"]): p for p in plan}
        self.assertEqual((by_split[("test", "art_01/b.mp4")]["start_s"], by_split[("test", "art_01/b.mp4")]["end_s"]), (0.0, 50.0))
        self.assertEqual(by_split[("train", "art_01/a.mp4")]["end_s"], 78.0)
        self.assertEqual(by_split[("val", "art_01/a.mp4")]["start_s"], 80.0)
        self.assertIn(("train", "art_01/p.jpg"), by_split)
        # 같은 영상이 test와 train/val에 함께 들어가지 않는다.
        self.assertFalse({p["path"] for p in plan if p["split"] == "test"} & {p["path"] for p in plan if p["split"] != "test"})

    def test_single_video_has_no_test(self):
        plan = plan_split([video("art_02", "a.mp4", 10)], val_tail=0.2, gap_s=2.0)
        self.assertEqual(sorted(p["split"] for p in plan), ["train", "val"])


class FrameSelectionTest(unittest.TestCase):
    def test_scaled_size_keeps_aspect_and_even(self):
        self.assertEqual(scaled_size(7680, 4320, 960), (960, 540))
        self.assertEqual(scaled_size(3024, 4032, 960), (720, 960))
        self.assertEqual(scaled_size(640, 360, 960), (640, 360))

    def test_blur_then_dedup(self):
        a, b = np.zeros((18, 32), np.float32), np.full((18, 32), 50, np.float32)
        statuses = select_frames([100, 100, 10, 100, 100], [a, a + 1, b, b, a], blur_ratio=0.5, dedup_mad=3.0)
        self.assertEqual(statuses, ["keep", "dup", "blur", "keep", "keep"])

    def test_sharpness_flat_vs_textured(self):
        flat = np.full((90, 160, 3), 128, np.uint8)
        textured = np.indices((90, 160)).sum(axis=0).astype(np.uint8)[..., None].repeat(3, axis=2) % 2 * 255
        self.assertEqual(sharpness_of(flat, 160), 0.0)
        self.assertGreater(sharpness_of(textured.astype(np.uint8), 160), 1000)


class AutolabelTest(unittest.TestCase):
    def test_filter_drops_small_and_full_frame_boxes(self):
        boxes = [
            (100, 100, 300, 400, 0.6, 0),  # 남김
            (10, 10, 30, 200, 0.5, 1),     # 짧은 변 20px → 먼 전시품
            (0, 0, 960, 540, 0.4, 2),      # 화면 전체 → 진열장·벽
        ]
        self.assertEqual(filter_boxes(boxes, 960, 540, min_short_side=32, max_area_ratio=0.85), boxes[:1])

    def test_yolo_line_is_normalized_center_format(self):
        self.assertEqual(yolo_line((240, 135, 720, 405, 0.9, 0), 960, 540), "0 0.500000 0.500000 0.500000 0.500000")


class TrainScoreTest(unittest.TestCase):
    def test_center_box_and_iou(self):
        boxes = [(0.1, 0.1, 0.1, 0.1), (0.55, 0.45, 0.2, 0.3)]
        self.assertEqual(center_box(boxes), boxes[1])
        self.assertIsNone(center_box([]))
        self.assertAlmostEqual(iou((0.5, 0.5, 0.2, 0.2), (0.5, 0.5, 0.2, 0.2)), 1.0)
        self.assertEqual(iou((0.2, 0.2, 0.1, 0.1), (0.8, 0.8, 0.1, 0.1)), 0.0)

    def test_center_hit_and_negative_fp(self):
        target, side = (0.5, 0.5, 0.3, 0.4), (0.9, 0.5, 0.1, 0.2)
        pairs = [
            ([target, side], [side, (0.51, 0.5, 0.3, 0.4)]),  # 중앙 예측이 정답 중앙과 겹침 → 적중
            ([target], [side]),                              # 옆 전시품만 찾음 → 실패
            ([target], []),                                  # 못 찾음 → 실패
            ([], []),                                        # 빈 장면, 박스 없음
            ([], [side]),                                    # 빈 장면에 박스 → 오탐
        ]
        self.assertEqual(score_images(pairs, center_iou=0.5),
                         {"center_hit": 0.3333, "center_images": 3, "negative_fp": 0.5, "negative_images": 2})


class LabelStudioExportTest(unittest.TestCase):
    def test_rectangle_percent_to_yolo_and_clipped(self):
        annotation = {"result": [
            {"type": "rectanglelabels", "value": {"x": 25, "y": 25, "width": 50, "height": 50}},
            {"type": "rectanglelabels", "value": {"x": 90, "y": -5, "width": 20, "height": 25}},  # 화면 밖은 자름
            {"type": "choices", "value": {}},
        ]}
        self.assertEqual(annotation_to_lines(annotation), [
            "0 0.500000 0.500000 0.500000 0.500000",
            "0 0.950000 0.100000 0.100000 0.200000",
        ])

    def test_spread_pick_is_even_and_bounded(self):
        self.assertEqual(spread_pick(list(range(10)), 2), [2, 7])
        self.assertEqual(spread_pick([1, 2], 5), [1, 2])
        self.assertEqual(spread_pick([1, 2], 0), [])

    def test_empty_submission_is_negative(self):
        self.assertEqual(annotation_to_lines({"result": []}), [])


if __name__ == "__main__":
    unittest.main()
