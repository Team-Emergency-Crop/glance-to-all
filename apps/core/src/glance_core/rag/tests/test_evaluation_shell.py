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

    def run_script(self, *args):
        return subprocess.run(["bash", str(SCRIPT), "--env-file", str(self.env_file),
                               "--output-dir", str(self.output), *args],
                              cwd=self.folder, env=self.env, capture_output=True, text=True, timeout=30)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_default_prepares_queries_once_and_replays_three_methods(self):
        result = self.run_script("--case-id", "S01-T5-01", "--no-progress")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][calls[0].index("--mode") + 1], "dialogue")
        self.assertEqual(calls[0][calls[0].index("--rewrite-mode") + 1], "conditional")
        source = calls[0][calls[0].index("--output") + 1]
        for row, method in zip(calls[1:], ("dense", "bm25", "hybrid")):
            self.assertEqual(row[row.index("--retrieval-mode") + 1], method)
            self.assertEqual(row[row.index("--queries-from") + 1], source)
            self.assertEqual(row[row.index("--rewrite-mode") + 1], "off")
        for row in calls:
            self.assertIn(str(self.env_file), row)
            self.assertIn("RAG_RERANK_ENABLED=false", row)
            self.assertEqual(row[row.index("--case-id") + 1], "S01-T5-01")

    def test_raw_baseline_runs_three_methods_without_query_source(self):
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
