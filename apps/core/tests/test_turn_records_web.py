"""Exercise direct turn record access, HTML escaping, and JSONL export."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from glance_core.main import app
from glance_core.orchestration.turn_record import ClientMetricsRecord, TurnRecord, TurnRecorder
from glance_core.orchestration.tts_audio import TurnAudio, write_turn_wav
from glance_core.voice import AudioPayload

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
        self.enterContext(patch.dict(os.environ, {"TURN_RECORD_DB": str(self.db_path), "TTS_AUDIO_DIR": ""}))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def audio(self, turn="turn-25", session="session", directory=None):
        return write_turn_wav(
            directory or self.db_path.parent / "tts",
            TurnAudio(session, turn, "user_speech", [AudioPayload(b"\x01\x00" * 240, 24000).to_wav()]),
        )

    def test_existing_wavs_join_only_their_turn_and_survive_recording_disabled(self):
        latest_audio = self.audio()
        older_audio = self.audio(turn="turn-0")
        unrelated = self.audio(session="other-session")
        page = self.client.get(PATH)
        card = page.text.split('<section class="turn-card">', 1)[1].split("</section>", 1)[0]
        self.assertIn(f'audio={latest_audio.name}', card)
        self.assertIn('<audio controls preload="none"', card)
        self.assertIn('download=1" download>', card)
        self.assertNotIn(older_audio.name, page.text)
        self.assertNotIn(unrelated.name, page.text)
        self.assertIn("저장된 음성 없음", page.text)
        self.assertIn("media-src 'self'", page.headers["content-security-policy"])
        older = self.client.get(PATH, params={"before": 2})
        self.assertIn(older_audio.name, older.text)
        self.assertNotIn(latest_audio.name, older.text)

        playback = self.client.get(PATH, params={"audio": latest_audio.name})
        download = self.client.get(PATH, params={"audio": latest_audio.name, "download": 1})
        self.assertEqual(playback.status_code, 200)
        self.assertEqual(playback.headers["content-type"], "audio/wav")
        self.assertEqual(playback.headers["content-disposition"], f'inline; filename="{latest_audio.name}"')
        self.assertEqual(download.headers["content-disposition"], f'attachment; filename="{latest_audio.name}"')
        self.assertEqual(download.headers["cache-control"], "no-store")
        self.assertEqual(playback.content, latest_audio.read_bytes())
        self.assertEqual(download.content, playback.content)
        # Native audio players seek using byte ranges; return valid partial WAV data.
        partial = self.client.get(PATH, params={"audio": latest_audio.name}, headers={"Range": "bytes=0-43"})
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, latest_audio.read_bytes()[:44])

    def test_custom_directory_and_multiple_files_for_an_interrupted_turn(self):
        custom = self.db_path.parent / "custom"
        first = self.audio(directory=custom)
        second = self.audio()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE turn_records SET status='cancelled' WHERE turn_id='turn-25'")
            db.commit()
        with patch.dict(os.environ, {"TTS_AUDIO_DIR": str(custom)}):
            page = self.client.get(PATH, params={"status": "cancelled"})
            self.assertEqual(page.text.count('<audio controls'), 2)
            self.assertIn(first.name, page.text)
            self.assertIn(second.name, page.text)
            self.assertIn("중단되기 전까지 전송된 음성입니다.", page.text)
            self.assertEqual(self.client.get(PATH, params={"audio": first.name}).content, first.read_bytes())

    def test_audio_rejects_traversal_symlinks_partial_files_and_deleted_files(self):
        audio = self.audio()
        outside = self.db_path.parent / "outside.wav"
        audio.rename(outside)
        audio.symlink_to(outside)
        partial = audio.with_name(audio.name + ".part")
        partial.write_bytes(outside.read_bytes())
        page = self.client.get(PATH)
        self.assertNotIn('<audio controls', page.text)
        for name in (audio.name, partial.name, "../outside.wav", str(outside), "turns.db", ""):
            with self.subTest(name=name):
                response = self.client.get(PATH + "?" + urlencode({"audio": name}))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.headers["cache-control"], "no-store")
        audio.unlink()
        restored = self.audio()
        self.assertIn(restored.name, self.client.get(PATH).text)
        restored.unlink()
        self.assertEqual(self.client.get(PATH, params={"audio": restored.name}).status_code, 404)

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
