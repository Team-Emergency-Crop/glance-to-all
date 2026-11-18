"""Batch ordering and fail-fast behavior with a local fake uv; no service calls."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[6]
SCRIPT = ROOT / "apps/core/src/glance_core/rag/evaluation/validate.sh"
KB_SCRIPT = SCRIPT.with_name("validate_kb.sh")


class EvaluationShellTests(unittest.TestCase):
    def setUp(self):
        if not (ROOT / "data/artifacts/knowledge-index/chunks.jsonl").exists():
            self.skipTest("Local corpus is distributed separately")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.log = self.folder / "calls.jsonl"
        self.env_file = self.folder / "api config.env"
        self.env_file.write_text("# fake configuration\n")
        self.output = self.folder / "experiment results"
        fake_uv = self.folder / "uv"
        fake_uv.write_text(f"#!{sys.executable}\n" + '''
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["BATCH_TEST_LOG"], "a") as f:
    f.write(json.dumps(args) + "\\n")
mode = args[args.index("--mode") + 1]
if os.environ.get("BATCH_FAIL_MODE") == mode:
    sys.exit(2)
for flag in ("--output", "--report"):
    pathlib.Path(args[args.index(flag) + 1]).write_text("{}\\n")
''')
        fake_uv.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.folder) + os.pathsep + os.environ["PATH"],
                    "BATCH_TEST_LOG": str(self.log)}

    def run_script(self, *args, script=SCRIPT):
        return subprocess.run(["bash", str(script), "--env-file", str(self.env_file),
                               "--output-dir", str(self.output), *args],
                              cwd=self.folder, env=self.env, capture_output=True, text=True, timeout=30)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_default_prepares_queries_once_and_replays_three_room_methods(self):
        result = self.run_script("--case-id", "S01-T5-01", "--no-progress")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][calls[0].index("--mode") + 1], "dialogue")
        self.assertEqual(calls[0][calls[0].index("--rewrite-mode") + 1], "conditional")
        self.assertEqual(calls[0][calls[0].index("--search-scope") + 1], "room")
        source = calls[0][calls[0].index("--output") + 1]
        combinations = [("room", method) for method in ("dense", "bm25", "hybrid")]
        for row, (scope, method) in zip(calls[1:], combinations):
            self.assertEqual(row[row.index("--retrieval-mode") + 1], method)
            self.assertEqual(row[row.index("--search-scope") + 1], scope)
            self.assertTrue(row[row.index("--output") + 1].endswith(f"{scope}-{method}.jsonl"))
            self.assertEqual(row[row.index("--queries-from") + 1], source)
            self.assertEqual(row[row.index("--rewrite-mode") + 1], "off")
        for row in calls:
            self.assertIn(str(self.env_file), row)
            self.assertIn("RAG_RERANK_ENABLED=false", row)
            self.assertEqual(row[row.index("--case-id") + 1], "S01-T5-01")
            self.assertTrue(row[row.index("--cases") + 1].endswith("scenario_cases_v2_corpus.json"))

    def test_raw_baseline_runs_three_room_methods_without_query_source(self):
        result = self.run_script("--rewrite-mode", "off")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 3)
        self.assertTrue(all("--queries-from" not in row for row in self.calls()))

    def test_existing_source_skips_preparation(self):
        source = self.folder / "existing source.jsonl"
        source.write_text("{}\n")
        result = self.run_script("--queries-from", str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 3)
        self.assertTrue(all(row[row.index("--queries-from") + 1] == str(source) for row in self.calls()))

    def test_explicit_both_preserves_six_combination_option(self):
        result = self.run_script("--search-scope", "both", "--rewrite-mode", "off")
        self.assertEqual(result.returncode, 0, result.stderr)
        scopes = [row[row.index("--search-scope") + 1] for row in self.calls()]
        self.assertEqual(scopes, ["room"] * 3 + ["corpus"] * 3)

    def test_kb_script_prepares_and_runs_only_corpus(self):
        result = self.run_script("--question-type", "T5", script=KB_SCRIPT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 4)
        for row in self.calls():
            self.assertEqual(row[row.index("--search-scope") + 1], "corpus")
            self.assertEqual(row[row.index("--question-type") + 1], "T5")
            self.assertTrue(row[row.index("--cases") + 1].endswith("scenario_cases_v2_corpus.json"))

    def test_kb_script_reuses_room_source_without_preparing_again(self):
        source = self.folder / "room source.jsonl"
        source.write_text("{}\n")
        result = self.run_script("--queries-from", str(source), script=KB_SCRIPT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 3)
        for row in self.calls():
            self.assertEqual(row[row.index("--mode") + 1], "retrieval")
            self.assertEqual(row[row.index("--search-scope") + 1], "corpus")
            self.assertEqual(row[row.index("--queries-from") + 1], str(source))

    def test_kb_script_rejects_scope_override(self):
        result = self.run_script("--search-scope", "room", script=KB_SCRIPT)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.output.exists())

    def test_kb_validation_only_needs_no_api_configuration(self):
        self.env_file.unlink()
        result = self.run_script("--validate-only", script=KB_SCRIPT)
        self.assertEqual(result.returncode, 0, result.stderr)
        coverage = json.loads(result.stdout)["label_coverage"]
        self.assertEqual(coverage["search_scope"], "corpus")
        self.assertTrue(coverage["metrics_ready"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.output.exists())

    def test_single_scope_selection_runs_only_three_methods(self):
        result = self.run_script("--search-scope", "corpus", "--rewrite-mode", "off")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 3)
        self.assertTrue(all(row[row.index("--search-scope") + 1] == "corpus" for row in self.calls()))

    def test_invalid_scope_is_rejected_before_any_run(self):
        result = self.run_script("--search-scope", "invalid")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.output.exists())

    def test_validation_only_does_not_require_uv_configuration_or_create_results(self):
        self.env_file.unlink()
        result = self.run_script("--validate-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.output.exists())

    def test_invalid_dataset_prevents_all_experiments(self):
        result = self.run_script("--cases", str(self.folder / "missing.json"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.output.exists())

    def test_preparation_failure_prevents_comparison(self):
        self.env["BATCH_FAIL_MODE"] = "dialogue"
        result = self.run_script()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(self.calls()), 1)

    def test_existing_output_directory_is_not_reused(self):
        self.output.mkdir()
        marker = self.output / "keep.txt"
        marker.write_text("preserve")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertEqual(marker.read_text(), "preserve")


if __name__ == "__main__":
    unittest.main()
