import asyncio
import os
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from glance.v1 import common_pb2, vision_pb2
from glance_vision.decision import (
    NO_ARTWORK,
    RECOGNIZED,
    UNCERTAIN,
    UNKNOWN,
    CatalogEntry,
    DecisionConfig,
    decide,
    load_catalog,
    load_decision_config,
)
from glance_vision.decision.config import config_from_dict
from glance_vision.embedding import Match
from glance_vision.grpc_server import VisionService
from glance_vision.pipeline import (
    TARGET_METADATA_KEY, TIMING_METADATA_KEY, VisionPipeline, format_timings, parse_timings,
)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
CATALOG = {
    "art_01": CatalogEntry("art_01", "760_85", "금관과 금허리띠"),
    "art_02": CatalogEntry("art_02", "760_27001", "뿔잔"),
    "art_10": CatalogEntry("art_10", None, None),
}
CONFIG = DecisionConfig(high=0.8, margin=0.1, low=0.7, candidates=3)


def matches(*pairs):
    return [Match(key, score) for key, score in pairs]


class DecideTest(unittest.TestCase):
    def test_no_target(self):
        self.assertEqual(decide(None, CATALOG, CONFIG).outcome, NO_ARTWORK)

    def test_recognized_sets_selected_and_candidates(self):
        d = decide(matches(("art_01", 0.93), ("art_10", 0.70), ("art_02", 0.65)), CATALOG, CONFIG)
        self.assertEqual((d.outcome, d.selected.artwork_id), (RECOGNIZED, "760_85"))
        # ID가 없는 작품은 candidates에서 뺀다.
        self.assertEqual([e.key for e, _ in d.candidates], ["art_01", "art_02"])

    def test_small_margin_is_uncertain(self):
        # Trash 항아리 사례: 높은 유사도지만 1·2위 차이가 거의 없음
        d = decide(matches(("art_02", 0.83), ("art_01", 0.828)), CATALOG, CONFIG)
        self.assertEqual((d.outcome, d.reason), (UNCERTAIN, "low_margin"))
        self.assertIsNone(d.selected)

    def test_mid_and_low_score(self):
        self.assertEqual(decide(matches(("art_01", 0.75), ("art_02", 0.4)), CATALOG, CONFIG).outcome, UNCERTAIN)
        self.assertEqual(decide(matches(("art_01", 0.6), ("art_02", 0.4)), CATALOG, CONFIG).outcome, UNKNOWN)

    def test_artwork_without_catalog_id_is_unknown(self):
        d = decide(matches(("art_10", 0.95), ("art_01", 0.6)), CATALOG, CONFIG)
        self.assertEqual((d.outcome, d.reason), (UNKNOWN, "no_catalog_id"))
        self.assertIsNone(d.selected)


class ConfigTest(unittest.TestCase):
    def test_yaml_files(self):
        config = load_decision_config(CONFIG_DIR / "s6_decision.yaml")
        self.assertLessEqual(config.low, config.high)
        catalog = load_catalog(CONFIG_DIR / "artworks.yaml")
        self.assertEqual(len(catalog), 17)
        self.assertEqual(catalog["art_01"].artwork_id, "760_85")
        # 17점 모두 확정. RAG 자료에 제목이 없는 record_id는 title이 비어 있다.
        self.assertTrue(all(entry.artwork_id for entry in catalog.values()))
        self.assertEqual((catalog["art_10"].artwork_id, catalog["art_10"].title), ("760_50000", "제의에 사용한 용기"))

    def test_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            config_from_dict({"high": 0.6, "low": 0.7})
        with self.assertRaises(ValueError):
            config_from_dict({"tau": 0.5})


class FakeContext:
    trailing = None

    async def abort(self, code, message):
        raise RuntimeError(code)

    def set_trailing_metadata(self, metadata):
        self.trailing = dict(metadata)


class FakePipeline:
    ready = True

    box = None

    def recognize_with_details(self, request):
        response = vision_pb2.RecognizeFrameResponse(metadata=request.metadata, frame_seq=request.frame_seq,
                                                     outcome=vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK)
        return response, {"decode": 2.04, "detect": 38.0, "embed": 0.0, "decide": 0.16, "total": 40.3}, self.box


def request(image=b"\xff\xd8\xff\xd9"):
    return vision_pb2.RecognizeFrameRequest(
        metadata=common_pb2.RequestMetadata(session_id="s", request_id="r"), frame_seq=7, image=image,
        mime_type="image/jpeg")


class ServiceTest(unittest.TestCase):
    def test_echoes_metadata_and_frame_seq(self):
        response = asyncio.run(VisionService(FakePipeline()).RecognizeFrame(request(), FakeContext()))
        self.assertEqual((response.metadata.request_id, response.frame_seq), ("r", 7))

    def test_stage_timings_go_to_trailing_metadata_not_body(self):
        context = FakeContext()
        response = asyncio.run(VisionService(FakePipeline()).RecognizeFrame(request(), context))
        self.assertEqual(context.trailing, {TIMING_METADATA_KEY: "decode=2.0;detect=38.0;embed=0.0;decide=0.2;total=40.3"})
        self.assertEqual(set(response.DESCRIPTOR.fields_by_name) & {"timings"}, set())

    def test_target_box_goes_to_trailing_metadata_when_present(self):
        pipeline = FakePipeline()
        pipeline.box = (0.125, 0.2, 0.6, 0.9, 0.91234)
        context = FakeContext()
        asyncio.run(VisionService(pipeline).RecognizeFrame(request(), context))
        self.assertEqual(context.trailing[TARGET_METADATA_KEY], "0.1250,0.2000,0.6000,0.9000,0.912")


class TimingFormatTest(unittest.TestCase):
    def test_round_trip_keeps_stage_order_and_drops_bad_items(self):
        text = format_timings({"total": 66.04, "decode": 2.1, "detect": 38, "embed": 25.3, "decide": 0.2})
        self.assertEqual(text, "decode=2.1;detect=38.0;embed=25.3;decide=0.2;total=66.0")
        self.assertEqual(parse_timings(text)["detect"], 38.0)
        self.assertEqual(parse_timings("decode=x;detect=-1;embed=3;extra=4;"), {"embed": 3.0})

    def test_unloaded_pipeline_is_unimplemented(self):
        import grpc

        with self.assertRaises(RuntimeError) as caught:
            asyncio.run(VisionService(VisionPipeline()).RecognizeFrame(request(), FakeContext()))
        self.assertEqual(caught.exception.args[0], grpc.StatusCode.UNIMPLEMENTED)


class PartialLoadTest(unittest.TestCase):
    def test_missing_embedding_keeps_pipeline_not_ready(self):
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            shutil.copytree(CONFIG_DIR, config)
            (config / "s5_embedding.yaml").write_text("embedding:\n  model_dir: /nonexistent\n", encoding="utf-8")
            pipeline = VisionPipeline(config)
            with mock.patch.dict(os.environ, {"VISION_EMBEDDING_MODEL_DIR": ""}), self.assertRaises(
                (FileNotFoundError, ValueError)
            ):
                pipeline.load()
            self.assertFalse(pipeline.ready)


def models_present() -> bool:
    try:
        VisionPipeline().load()
        return True
    except (FileNotFoundError, ValueError):
        return False


@unittest.skipUnless(models_present(), "모델이 data/artifacts에 없음")
class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pipeline = VisionPipeline()
        cls.pipeline.load()

    def test_blank_frame_is_no_artwork(self):
        jpeg = cv2.imencode(".jpg", np.full((540, 960, 3), 128, np.uint8))[1].tobytes()
        response, timings = self.pipeline.recognize_with_timings(request(jpeg))
        self.assertEqual(response.outcome, vision_pb2.RECOGNITION_OUTCOME_NO_ARTWORK)
        self.assertEqual(response.frame_seq, 7)
        self.assertIn("+", response.model_version)
        self.assertEqual(set(timings), {"decode", "detect", "embed", "decide", "total"})
        self.assertGreaterEqual(timings["total"], timings["decode"] + timings["detect"] + timings["embed"] + timings["decide"])

    def test_bad_jpeg_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.pipeline.process(b"not a jpeg")


if __name__ == "__main__":
    unittest.main()


class TargetBoxTest(unittest.TestCase):
    """모델 없이 가짜 검출기로 S3 대상 박스가 화면 비율 좌표로 나오는지 본다."""

    def test_target_box_is_normalized_and_clipped(self):
        from glance_vision.detection import Detection
        from glance_vision.pipeline import CONFIG_DIR, format_target
        from glance_vision.targeting import load_targeting_config

        pipeline = VisionPipeline()
        pipeline.targeting = load_targeting_config(CONFIG_DIR / "s3_targeting.yaml")
        pipeline.embedder = mock.Mock(search=lambda crop: [])
        pipeline.decision = mock.Mock()
        pipeline.catalog = {}
        pipeline.detector = mock.Mock(detect=lambda frame: [Detection(240.0, 108.0, 1000.0, 540.0, 0.9)])
        jpeg = cv2.imencode(".jpg", np.full((540, 960, 3), 128, np.uint8))[1].tobytes()
        result = pipeline.process(jpeg)
        self.assertEqual(result.target_box, (0.25, 0.2, 1.0, 1.0, 0.9))
        self.assertEqual(format_target(result.target_box), "0.2500,0.2000,1.0000,1.0000,0.900")

        pipeline.detector = mock.Mock(detect=lambda frame: [])
        self.assertIsNone(pipeline.process(jpeg).target_box)
        self.assertIsNone(format_target(None))
