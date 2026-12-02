"""Exercise direct turn record access, HTML escaping, and JSONL export."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from glance_core.main import app
from glance_core.orchestration.turn_record import ClientMetricsRecord, TurnRecord, TurnRecorder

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
        self.enterContext(patch.dict(os.environ, {"TURN_RECORD_DB": str(self.db_path)}))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_html_escapes_records_and_pages_by_id(self):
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

    def test_combined_filters_keep_selection_across_pages(self):
        recorder = TurnRecorder(str(self.db_path))
        try:
            for trigger, status, artwork_id, question in (
                ("auto_commentary", "completed", None, "자동 해설 예시"),
                ("user_speech", "cancelled", None, "취소된 발화"),
                ("user_speech", "completed", "artwork-1", "인식된 발화"),
            ):
                recorder.record(
                    TurnRecord("other-session", question, trigger, status, artwork_id=artwork_id, question=question)
                )
        finally:
            recorder.close()

        filters = {"status": "completed", "trigger": "user_speech", "recognition": "unrecognized"}
        page = self.client.get(PATH, params=filters)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.text.count('class="turn-card"'), 25)
        self.assertIn("확정 작품 없음", page.text.split('<section class="turn-card">', 1)[1].split("<details>", 1)[0])
        for excluded in ("자동 해설 예시", "취소된 발화", "인식된 발화", "질문 0"):
            self.assertNotIn(excluded, page.text)
        self.assertIn("status=completed&amp;trigger=user_speech&amp;recognition=unrecognized&amp;before=2", page.text)

        older = self.client.get(PATH, params={**filters, "before": 2})
        self.assertEqual(older.text.count('class="turn-card"'), 1)
        self.assertIn("질문 0", older.text)
        self.assertIn('<option value="unrecognized" selected>', older.text)

        recognized = self.client.get(PATH, params={**filters, "recognition": "recognized"})
        card = recognized.text.split('<section class="turn-card">', 1)[1].split("<details>", 1)[0]
        self.assertIn("작품 인식됨", card)
        self.assertIn("인식된 발화", card)

    def test_download_has_all_rows_and_cli_field_types(self):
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

    def test_client_metrics_join_turn_in_page_and_download(self):
        recorder = TurnRecorder(str(self.db_path))
        try:
            recorder.record(ClientMetricsRecord(
                "session", "aiui_stt", "completed", turn_id="turn-25", client_utterance_id="u25",
                timings={"stop_to_submit_ms": 812.5}, counts={"underrun_count": 0},
            ))
            recorder.record(ClientMetricsRecord("other", "aiui_stt", "completed", turn_id="turn-25"))
        finally:
            recorder.close()
        page = self.client.get(PATH)
        card = page.text.split('<section class="turn-card">', 1)[1].split("</section>", 1)[0]
        self.assertIn("stop_to_submit_ms", card)
        self.assertEqual(card.count("aiui_stt"), 1)  # 다른 세션의 같은 turn_id는 섞지 않는다.
        rows = [json.loads(line) for line in self.client.get(PATH, params={"download": 1}).text.splitlines()]
        self.assertEqual(rows[-1]["client_metrics"], [{
            "input_mode": "aiui_stt", "status": "completed", "reason": None,
            "timings": {"stop_to_submit_ms": 812.5}, "counts": {"underrun_count": 0},
        }])
        self.assertEqual(rows[0]["client_metrics"], [])

    def test_database_without_client_metrics_table_still_renders(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("DROP TABLE client_metrics")
            db.commit()
        self.assertEqual(self.client.get(PATH).status_code, 200)
        rows = [json.loads(line) for line in self.client.get(PATH, params={"download": 1}).text.splitlines()]
        self.assertEqual(rows[-1]["client_metrics"], [])

    def test_missing_database_is_not_created(self):
        missing = self.db_path.with_name("missing.db")
        with patch.dict(os.environ, {"TURN_RECORD_DB": str(missing)}):
            self.assertEqual(self.client.get(PATH).status_code, 503)
            self.assertEqual(self.client.get(PATH + "?download=1").status_code, 503)
        self.assertFalse(missing.exists())
