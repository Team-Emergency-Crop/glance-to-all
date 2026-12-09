import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from glance_core.orchestration.frame_store import FrameSaver, SavedFrame


class FrameSaverTest(unittest.TestCase):
    def test_off_when_env_empty(self):
        with patch.dict(os.environ, {"FRAME_SAVE_DIR": " "}):
            self.assertIsNone(FrameSaver.from_env())

    def test_writes_jpeg_and_jsonl_line(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FRAME_SAVE_DIR": tmp}):
            saver = FrameSaver.from_env()
            saver.save(SavedFrame("../s/1", 7, b"\xff\xd8jpeg", {"outcome": "UNCERTAIN", "target_box": [0.1, 0.2, 0.3, 0.4, 0.9]}))
            saver.join()
            jpgs = list(Path(tmp).glob("*.jpg"))
            self.assertEqual(len(jpgs), 1)
            self.assertNotIn("/", jpgs[0].name.replace(tmp, ""))
            self.assertEqual(jpgs[0].read_bytes(), b"\xff\xd8jpeg")
            line = json.loads((Path(tmp) / "frames.jsonl").read_text())
            self.assertEqual((line["file"], line["frame_seq"], line["outcome"]), (jpgs[0].name, 7, "UNCERTAIN"))

    def test_stops_at_max_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            saver = FrameSaver(Path(tmp), max_frames=2)
            for seq in range(4):
                saver.save(SavedFrame("s", seq, b"x", {}))
            saver.join()
            self.assertEqual(len(list(Path(tmp).glob("*.jpg"))), 2)


if __name__ == "__main__":
    unittest.main()
