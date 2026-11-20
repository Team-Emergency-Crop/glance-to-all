"""실제 KB·외부 API 없이 원본 보존, 검증 실패, 정제와 E2E 상태를 검사합니다."""

import argparse
import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path

# 하이픈이 있는 실행 파일을 모듈로 읽되 main은 실행하지 않습니다.
SCRIPT = Path(__file__).resolve().parents[1] / "rag-preprocessing.py"
SPEC = importlib.util.spec_from_file_location("rag_preprocessing", SCRIPT)
preprocessing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preprocessing)


def document(text="전시품 설명입니다.", *, background=False, doc_id=None):
    """원문을 Git에 복제하지 않고 작고 결정적인 공통 문서 fixture를 만듭니다."""
    identifier = doc_id or (
        "background:knowledge-1" if background else "exhibit:759_9256:description"
    )
    return {
        "schema_version": "gta-document-v1",
        "doc_id": identifier,
        "doc_type": "background" if background else "exhibit",
        "title": "검사용 문서",
        "text": text,
        "metadata": {
            "source": "검사용 출처",
            "source_url": None,
            "source_title": None,
            "text_language": "ko",
            "source_language": None,
            "content_kind": "user_provided_text"
            if background
            else "museum_description",
            "record_ids": ["759_9256"],
            "entity_ids": ["entity-1"] if background else [],
            "knowledge_ids": [identifier.removeprefix("background:")]
            if background
            else [],
            "qualifier": "",
            "attributes": {},
            "rooms": [],
            "e2e_selection_status": "unconfigured",
            "is_e2e_exhibit": None,
            "e2e_record_ids": [],
        },
        "provenance": {
            "raw_text_hash": preprocessing.sha256(text),
            "text_hash": preprocessing.sha256(text),
            "context_refs": [],
            "quality_flags": [],
            "preprocessing_status": "pending",
            "preprocess_version": None,
            "indexable": None,
            "input_file": "존재하지_않아도_되는_수집이력.jsonl",
            "mapping_note": "주변 지식과 작품 사실을 구분합니다.",
        },
    }


class PreprocessingTests(unittest.TestCase):
    """후속 청킹에 잘못된 문서나 상태가 전달되지 않는지 확인합니다."""

    def test_cleaning_preserves_paragraphs_hanja_and_original_document(self):
        original = document("  <동여도>\r\n\r\n가\t陶器  13㎝로 추정된다.\x00  ")
        before = deepcopy(original)
        result, _ = preprocessing.preprocess_document(original, None)
        self.assertEqual(result["text"], "<동여도>\n\n가 陶器 13㎝로 추정된다.")
        self.assertEqual(original, before)
        self.assertEqual(result["metadata"], before["metadata"])
        self.assertEqual(
            result["provenance"]["raw_text_hash"], before["provenance"]["raw_text_hash"]
        )
        self.assertEqual(
            result["provenance"]["mapping_note"], before["provenance"]["mapping_note"]
        )
        again, _ = preprocessing.preprocess_document(result, None)
        self.assertEqual(again, result)

    def test_confirmed_year_edit_is_allowed_but_unrelated_edits_are_not(self):
        identifier = next(iter(preprocessing.CONFIRMED_INPUT_CORRECTIONS))
        doc = document(
            "1322년(공민왕 22)에 만든 기록이다.", background=True, doc_id=identifier
        )
        original_hash = doc["provenance"]["raw_text_hash"]
        doc["text"] = "1373년(공민왕 22)에 만든 기록이다."
        self.assertTrue(preprocessing.validate_document(doc))
        result, _ = preprocessing.preprocess_document(doc, None)
        self.assertEqual(result["provenance"]["raw_text_hash"], original_hash)
        self.assertEqual(
            result["provenance"]["text_hash"], preprocessing.sha256(result["text"])
        )
        self.assertIn("1373년", result["text"])
        doc["text"] += " 확인되지 않은 다른 수정."
        with self.assertRaisesRegex(ValueError, "text_hash"):
            preprocessing.validate_document(doc)

    def test_footnote_rules_preserve_surrounding_words_and_numbers(self):
        identifier = next(iter(preprocessing.FOOTNOTE_REPLACEMENTS))
        doc = document(
            "1373년의 절본주12형태, 13㎝이다.", background=True, doc_id=identifier
        )
        result, _ = preprocessing.preprocess_document(doc, None)
        self.assertEqual(result["text"], "1373년의 절본 형태, 13㎝이다.")
        self.assertTrue(result["provenance"]["indexable"])
        unknown = document("확인하지 않은 용어주99의 설명")
        result, _ = preprocessing.preprocess_document(unknown, None)
        self.assertEqual(result["text"], unknown["text"])
        self.assertFalse(result["provenance"]["indexable"])

    def test_encyclopedia_footnotes_are_removed_without_a_document_id_rule(self):
        doc = document(
            "십회향(十廻向)주1이라고 한다. 존숭주15받았다.\n\n"
            "투창주2 유무를 살핀다. 1373년, 13㎝, 2,000여 명.",
            background=True,
        )
        doc["metadata"]["source"] = "한국민족문화대백과사전"
        before = deepcopy(doc)
        result, entry = preprocessing.preprocess_document(doc, None)
        self.assertEqual(
            result["text"],
            "십회향(十廻向)이라고 한다. 존숭받았다.\n\n"
            "투창 유무를 살핀다. 1373년, 13㎝, 2,000여 명.",
        )
        self.assertTrue(result["provenance"]["indexable"])
        self.assertIn("korean_footnote_marker", entry["changes"])
        self.assertEqual(doc, before)
        self.assertEqual(result["metadata"], before["metadata"])
        self.assertEqual(result["provenance"]["raw_text_hash"], before["provenance"]["raw_text_hash"])
        self.assertEqual(result["provenance"]["text_hash"], preprocessing.sha256(result["text"]))
        self.assertEqual(preprocessing.validate_document(result), [])
        again, repeated = preprocessing.preprocess_document(result, None)
        self.assertEqual(again, result)
        self.assertFalse(repeated["changed"])

    def test_wikipedia_citations_and_thin_space_page_locators_are_removed(self):
        doc = document(
            "1373년의 설명.[1][87]\n\n"
            "전승이다.[1]:\u200a102\u200a 다음 문장.[4]:\u200a44–45\n"
            "수량[2]: 13개. 연도[3]:\u200a1373년.",
            background=True,
        )
        doc["metadata"]["source"] = "Wikipedia"
        doc["provenance"]["source_excerpt"] = doc["text"]
        before = deepcopy(doc)
        result, entry = preprocessing.preprocess_document(doc, None)
        self.assertEqual(
            result["text"],
            "1373년의 설명.\n\n전승이다. 다음 문장.\n수량: 13개. 연도: 1373년.",
        )
        self.assertTrue(result["provenance"]["indexable"])
        self.assertIn("numeric_citation_marker", entry["changes"])
        self.assertEqual(doc, before)
        self.assertEqual(result["provenance"]["source_excerpt"], before["text"])
        self.assertEqual(result["provenance"]["raw_text_hash"], before["provenance"]["raw_text_hash"])
        self.assertEqual(preprocessing.validate_document(result), [])
        again, repeated = preprocessing.preprocess_document(result, None)
        self.assertEqual(again, result)
        self.assertFalse(repeated["changed"])

    def test_frequencies_and_non_citation_brackets_are_preserved(self):
        text = "매주1회, 주2일, 주 3회, 주12시간, 경주2024년. [1, 2] [그림 1] [[1]] [A1]"
        for source in ("한국민족문화대백과사전", "Wikipedia"):
            with self.subTest(source=source):
                doc = document(text, background=True)
                doc["metadata"]["source"] = source
                result, _ = preprocessing.preprocess_document(doc, None)
                self.assertEqual(result["text"], text)
                self.assertTrue(result["provenance"]["indexable"])
        doc = document("검토 전 자료[1]와 [87] 표기")
        result, _ = preprocessing.preprocess_document(doc, None)
        self.assertEqual(result["text"], doc["text"])

    def test_citation_cleanup_does_not_clear_review_flags_or_prior_hold(self):
        for indexable, flags in (
            (None, ["selected_paragraph_has_no_inline_citation"]),
            (False, ["unreviewed_footnote", "needs_review"]),
        ):
            with self.subTest(indexable=indexable):
                doc = document("설명이다.[1]", background=True)
                doc["metadata"]["source"] = "Wikipedia"
                doc["provenance"].update(quality_flags=flags, indexable=indexable)
                if indexable is False:
                    doc["provenance"].update(
                        preprocessing_status="completed", preprocess_version="review-v1"
                    )
                preprocessing.validate_document(doc)
                result, entry = preprocessing.preprocess_document(doc, None)
                self.assertEqual(result["text"], "설명이다.")
                self.assertFalse(result["provenance"]["indexable"])
                self.assertEqual(result["provenance"]["quality_flags"], flags)
                self.assertTrue(entry["hold_reasons"])

    def test_manual_approval_with_source_limit_is_preserved(self):
        doc = document("일반적인 발원 개념 설명.", background=True)
        notes = [{"code": "manual_indexing_approved", "note": "출처 한계를 보존하고 사용 승인"}]
        doc["provenance"].update(
            preprocessing_status="completed", preprocess_version="manual-review-v1",
            indexable=True, quality_flags=["source_access_limited"], review_notes=notes,
        )
        preprocessing.validate_document(doc)
        result, entry = preprocessing.preprocess_document(doc, None)
        self.assertTrue(result["provenance"]["indexable"])
        self.assertEqual(result["provenance"]["quality_flags"], ["source_access_limited"])
        self.assertEqual(result["provenance"]["review_notes"], notes)
        self.assertEqual(entry["hold_reasons"], [])

    def test_existing_hold_is_not_automatically_approved(self):
        doc = document()
        doc["provenance"].update(
            preprocessing_status="completed",
            preprocess_version="review-v1",
            indexable=False,
            quality_flags=["needs_review"],
        )
        preprocessing.validate_document(doc)
        result, entry = preprocessing.preprocess_document(doc, None)
        self.assertFalse(result["provenance"]["indexable"])
        self.assertIn("needs_review", result["provenance"]["quality_flags"])
        self.assertTrue(entry["hold_reasons"])

    def test_map_differences_are_recorded_without_holding_either_document(self):
        # 원본 재처리와 이전 보류 결과 재처리 모두 지도 사유만으로 차단하지 않습니다.
        for identifier, (marker, flag, _) in preprocessing.MAP_REVIEW_RULES.items():
            for previous_hold in (False, True):
                with self.subTest(doc_id=identifier, previous_hold=previous_hold):
                    doc = document(f"지도 설명: {marker}.", doc_id=identifier)
                    doc["metadata"]["record_ids"] = ["759_29242"]
                    if previous_hold:
                        doc["provenance"].update(
                            preprocessing_status="completed",
                            preprocess_version="rag-preprocessing-v1",
                            indexable=False,
                            quality_flags=[flag],
                        )
                    preprocessing.validate_document(doc)
                    original = deepcopy(doc)
                    result, entry = preprocessing.preprocess_document(doc, None)
                    self.assertTrue(result["provenance"]["indexable"])
                    self.assertIn(flag, result["provenance"]["quality_flags"])
                    self.assertEqual(entry["hold_reasons"], [])
                    self.assertTrue(entry["review_notes"])
                    self.assertEqual(result["text"], original["text"])
                    self.assertEqual(result["metadata"], original["metadata"])
                    self.assertEqual(doc, original)
                    again, _ = preprocessing.preprocess_document(result, None)
                    self.assertEqual(again, result)

    def test_map_acceptance_keeps_other_holds_and_new_errors(self):
        # 승인 범위는 해당 문서의 지도 차이뿐이며 각주나 별도 보류는 유지합니다.
        for identifier, (marker, flag, _) in preprocessing.MAP_REVIEW_RULES.items():
            doc = document(f"{marker}, 미검토 각주주99.", doc_id=identifier)
            result, _ = preprocessing.preprocess_document(doc, None)
            self.assertFalse(result["provenance"]["indexable"])
            self.assertIn("unreviewed_footnote", result["provenance"]["quality_flags"])
            doc = document(marker, doc_id=identifier)
            doc["provenance"].update(
                preprocessing_status="completed",
                preprocess_version="review-v1",
                indexable=False,
                quality_flags=[flag, "needs_review"],
            )
            result, _ = preprocessing.preprocess_document(doc, None)
            self.assertFalse(result["provenance"]["indexable"])
            doc["provenance"]["quality_flags"] = []
            result, _ = preprocessing.preprocess_document(doc, None)
            self.assertFalse(result["provenance"]["indexable"])
            other = document(marker)
            other["provenance"]["quality_flags"] = [flag]
            result, _ = preprocessing.preprocess_document(other, None)
            self.assertFalse(result["provenance"]["indexable"])

    def test_missing_url_empty_attributes_and_short_hanja_are_allowed(self):
        doc = document("龍首를 捉手달고, 下三脚을 달았음.")
        self.assertEqual(preprocessing.validate_document(doc), [])
        result, _ = preprocessing.preprocess_document(doc, None)
        self.assertTrue(result["provenance"]["indexable"])
        self.assertIsNone(result["metadata"]["source_url"])

    def test_json_duplicate_ids_and_orphan_references_are_reported(self):
        for raw in ('{"a":1,"a":2}', '{"a":NaN}', '{"extra":1e999}'):
            with self.assertRaises(ValueError):
                preprocessing.strict_json(raw)
        doc = document()
        bg = document(background=True)
        bg["metadata"]["record_ids"] = ["missing"]
        raw = "\n".join(json.dumps(item) for item in [doc, doc, bg]).encode()
        _, errors = preprocessing.load_documents(raw, progress=False)
        self.assertEqual([error["line"] for error in errors], [2, 3])

    def test_e2e_selection_marks_exhibits_and_background_without_filtering(self):
        for background in (False, True):
            doc = document(background=background)
            selected, _ = preprocessing.preprocess_document(doc, {"759_9256"})
            self.assertEqual(selected["metadata"]["e2e_record_ids"], ["759_9256"])
            self.assertIs(
                selected["metadata"]["is_e2e_exhibit"], None if background else True
            )
            other, _ = preprocessing.preprocess_document(doc, {"another-id"})
            self.assertEqual(other["metadata"]["e2e_record_ids"], [])
            self.assertTrue(other["provenance"]["indexable"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "selection.json"
            for selection in ([], ["missing"], ["759_9256", "759_9256"]):
                path.write_text(json.dumps(selection), encoding="utf-8")
                with self.assertRaises(ValueError):
                    preprocessing.load_e2e_ids(path, [(1, document(), [])])

    def test_invalid_input_writes_report_without_partial_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, output, report = (
                root / "input.jsonl",
                root / "output.jsonl",
                root / "report.json",
            )
            source.write_text(json.dumps(document()) + "\nnot json\n", encoding="utf-8")
            before = source.read_bytes()
            args = argparse.Namespace(
                input=source,
                output=output,
                report=report,
                e2e_ids=None,
                no_progress=True,
                dry_run=False,
                overwrite=False,
            )
            with redirect_stderr(io.StringIO()):
                self.assertEqual(preprocessing.run(args), 2)
            self.assertFalse(output.exists())
            self.assertEqual(source.read_bytes(), before)
            self.assertEqual(
                json.loads(report.read_text(encoding="utf-8"))["validation_errors"][0][
                    "line"
                ],
                2,
            )

    def test_success_retains_held_documents_and_protects_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            doc = document("確認되지 않은 각주주99가 있다.")
            source, output, report = (
                root / "input.jsonl",
                root / "output.jsonl",
                root / "report.json",
            )
            source.write_text(json.dumps(doc) + "\n", encoding="utf-8")
            args = argparse.Namespace(
                input=source,
                output=output,
                report=report,
                e2e_ids=None,
                no_progress=True,
                dry_run=False,
                overwrite=False,
            )
            with redirect_stdout(io.StringIO()):
                self.assertEqual(preprocessing.run(args), 0)
            self.assertFalse(
                json.loads(output.read_text(encoding="utf-8"))["provenance"][
                    "indexable"
                ]
            )
            summary = json.loads(report.read_text(encoding="utf-8"))["summary"]
            self.assertEqual((summary["documents"], summary["held"]), (1, 1))
            saved = output.read_bytes()
            with self.assertRaises(ValueError):
                preprocessing.run(args)
            self.assertEqual(output.read_bytes(), saved)
            args.output, args.overwrite = source, True
            with self.assertRaises(ValueError):
                preprocessing.run(args)

    def test_report_parent_error_does_not_publish_processed_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocker = root / "not-a-directory"
            blocker.write_text("keep", encoding="utf-8")
            output = root / "output.jsonl"
            with self.assertRaises(OSError):
                preprocessing.write_outputs(
                    [(output, "result\n"), (blocker / "report.json", "{}\n")],
                    overwrite=False,
                )
            self.assertFalse(output.exists())
            self.assertEqual(blocker.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
