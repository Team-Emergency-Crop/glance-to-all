"""Exercise the public read switch, HTML escaping, and export through the Core router."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from glance_core.main import app
from glance_core.orchestration.turn_record import TurnRecord, TurnRecorder

PATH = "/team/turn-records"


class TurnRecordsWebTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(directory) / "turns.db"
        recorder = TurnRecorder(str(self.db_path))
        try:
            for number in range(26):
                recorder.record(
                    TurnRecord(
                        "session", f"turn-{number}", "user_speech", "completed",
                        question="<script>example</script>" if number == 25 else f"질문 {number}",
                        answer="합성 답변", sources=["source"], timings={"stt_ms": 10},
                    )
                )
        finally:
            recorder.close()
        self.enterContext(patch.dict(os.environ, {
            "TURN_RECORD_DB": str(self.db_path),
            "TURN_RECORD_WEB_ENABLED": "false",
        }))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_disabled_view_and_download(self):
        self.assertEqual(self.client.head(PATH).status_code, 404)
        for url in (PATH, PATH + "?download=1"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("합성 답변", response.text)

    def test_enabled_html_escapes_records_and_pages_by_id(self):
        with patch.dict(os.environ, {"TURN_RECORD_WEB_ENABLED": "true"}):
            self.assertEqual(self.client.head(PATH).status_code, 200)
            latest = self.client.get(PATH)
            older = self.client.get(PATH, params={"before": 2})
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.headers["cache-control"], "no-store")
        self.assertIn("&lt;script&gt;example&lt;/script&gt;", latest.text)
        self.assertNotIn("<script>example</script>", latest.text)
        self.assertIn("?before=2", latest.text)
        self.assertNotIn("질문 0", latest.text)
        self.assertEqual(older.status_code, 200)
        self.assertIn("질문 0", older.text)
        self.assertNotIn("질문 1", older.text)

    def test_download_has_all_rows_and_cli_field_types(self):
        with patch.dict(os.environ, {"TURN_RECORD_WEB_ENABLED": "true"}):
            response = self.client.get(PATH, params={"download": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-disposition"], 'attachment; filename="turns.jsonl"')
        self.assertEqual(response.headers["cache-control"], "no-store")
        rows = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual([row["turn_id"] for row in rows], [f"turn-{i}" for i in range(26)])
        self.assertEqual(rows[-1]["question"], "<script>example</script>")
        self.assertEqual(rows[-1]["sources"], ["source"])
        self.assertEqual(rows[-1]["timings"], {"stt_ms": 10})
        self.assertNotIn("id", rows[-1])

    def test_missing_database_is_not_created(self):
        missing = self.db_path.with_name("missing.db")
        with patch.dict(os.environ, {"TURN_RECORD_WEB_ENABLED": "true", "TURN_RECORD_DB": str(missing)}):
            self.assertEqual(self.client.get(PATH).status_code, 503)
            self.assertEqual(self.client.get(PATH + "?download=1").status_code, 503)
        self.assertFalse(missing.exists())
