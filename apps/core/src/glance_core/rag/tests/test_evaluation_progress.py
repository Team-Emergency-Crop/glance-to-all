"""Progress counts persisted cases, cleans up on failure, and leaves stdout as JSON."""

import asyncio
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from glance_core.rag.config import RagSettings
from glance_core.rag.evaluation.__main__ import execute, parser
from glance_core.rag.evaluation.cases import load_cases
from glance_core.rag.evaluation.runner import run_suite
from glance_core.rag.tests.test_evaluation_metrics import DATA


class ProgressBackend:
    def __init__(self, *, startup_error=False, cancel=False):
        self.startup_error = startup_error
        self.cancel = cancel
        self.closed = False

    async def __aenter__(self):
        if self.startup_error:
            raise ValueError("startup failed")
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def execute(self, case, question, history, *, auto=False):
        if self.cancel:
            raise asyncio.CancelledError
        return {"status": "completed", "answer": "answer", "candidates": [],
                "final_evidence": [], "retrieval_status": "empty", "elapsed_ms": 1}


class RecordingBar:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.n = 0
        self.closed = False
        self.postfixes = []
        self.disabled = kwargs["disable"] is True or (
            kwargs["disable"] is None and not kwargs["file"].isatty()
        )

    def __enter__(self):
        if not self.disabled:
            self.options["file"].write("progress\n")
        return self

    def __exit__(self, *_):
        self.closed = True

    def update(self, count):
        self.n += count

    def set_description(self, description):
        self.description = description

    def set_postfix(self, values, *, refresh):
        self.postfixes.append((self.n, dict(values)))


class TerminalBuffer(io.StringIO):
    def isatty(self):
        return True


class SuiteProgressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = load_cases(DATA)

    async def test_all_outcomes_advance_only_after_raw_case_is_saved(self):
        statuses = ["completed", "error", "timeout", "blocked", "precondition_unmet"]
        selected = self.data["cases"][:len(statuses)]
        output, notifications = io.StringIO(), []

        def progress(case_id, status):
            # The manifest is already saved. A finished callback requires its case row too.
            saved = [json.loads(line) for line in output.getvalue().splitlines()]
            notifications.append((case_id, status, len(saved) - 1))
            if status is not None:
                self.assertEqual((saved[-1]["case_id"], saved[-1]["status"]), (case_id, status))

        returns = [{"case_id": case["id"], "status": status}
                   for case, status in zip(selected, statuses)]
        with patch("glance_core.rag.evaluation.runner.run_case", new=AsyncMock(side_effect=returns)):
            await run_suite(self.data, selected, object(), output, mode="retrieval",
                            settings=RagSettings(), progress=progress)
        self.assertEqual(notifications, [entry for index, (case, status) in
                         enumerate(zip(selected, statuses)) for entry in
                         ((case["id"], None, index), (case["id"], status, index + 1))])

    async def test_write_failure_does_not_announce_case_as_processed(self):
        class FailingOutput(io.StringIO):
            def write(self, value):
                if '"type": "case"' in value:
                    raise OSError("disk full")
                return super().write(value)

        notifications = []
        selected = self.data["cases"][:1]
        with self.assertRaises(OSError):
            await run_suite(self.data, selected, ProgressBackend(), FailingOutput(), mode="retrieval",
                            settings=RagSettings(), progress=lambda *event: notifications.append(event))
        self.assertEqual(notifications, [(selected[0]["id"], None)])

    async def test_cancelled_case_is_not_counted_as_saved(self):
        notifications, output = [], io.StringIO()
        selected = self.data["cases"][:1]
        with self.assertRaises(asyncio.CancelledError):
            await run_suite(self.data, selected, ProgressBackend(cancel=True), output, mode="retrieval",
                            settings=RagSettings(), progress=lambda *event: notifications.append(event))
        self.assertEqual(notifications, [(selected[0]["id"], None)])
        self.assertEqual(len(output.getvalue().splitlines()), 1)


class CliProgressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = load_cases(DATA)

    async def run_cli(self, folder, *, data=None, case_id=None, no_progress=False,
                      terminal=True, backend=None):
        args = ["run", "--mode", "retrieval", "--output", str(Path(folder) / "raw.jsonl")]
        if case_id:
            args += ["--case-id", case_id]
        if no_progress:
            args += ["--no-progress"]
        stdout, stderr = io.StringIO(), TerminalBuffer() if terminal else io.StringIO()
        bars = []

        def bar_factory(**kwargs):
            bars.append(RecordingBar(**kwargs))
            return bars[-1]

        self.bars = bars
        with patch("glance_core.rag.evaluation.__main__.LiveBackend", return_value=backend or ProgressBackend()), \
             patch("glance_core.rag.evaluation.__main__.RagSettings.from_env", return_value=RagSettings()), \
             patch("glance_core.rag.evaluation.__main__.tqdm", side_effect=bar_factory), \
             patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = await execute(parser().parse_args(args), data or self.data, {})
        return code, json.loads(stdout.getvalue()), stderr.getvalue(), bars[0]

    async def test_selected_count_and_stderr_preserve_json_stdout(self):
        with tempfile.TemporaryDirectory() as folder:
            code, report, stderr, bar = await self.run_cli(folder, case_id=self.data["cases"][0]["id"])
        self.assertEqual(code, 0)
        self.assertTrue(report["complete"])
        self.assertEqual(report["summary"]["cases"], 1)
        self.assertEqual(bar.options["total"], 1)
        self.assertEqual(bar.n, 1)
        self.assertTrue(bar.closed)
        self.assertIn("progress", stderr)
        self.assertEqual(bar.postfixes[0][1]["status"], "running")
        self.assertEqual(bar.postfixes[-1][1]["completed"], 1)

    async def test_total_uses_loaded_dataset_not_hardcoded_65(self):
        data = copy.deepcopy(self.data)
        first = data["cases"][0]
        data["cases"] = [{**first, "id": f"case-{index}"} for index in range(208)]
        with tempfile.TemporaryDirectory() as folder:
            code, report, _, bar = await self.run_cli(folder, data=data, no_progress=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["summary"]["cases"], 208)
        self.assertEqual((bar.options["total"], bar.n), (208, 208))

    async def test_no_progress_and_nonterminal_outputs_are_quiet(self):
        for no_progress, terminal in ((True, True), (False, False)):
            with self.subTest(no_progress=no_progress, terminal=terminal), tempfile.TemporaryDirectory() as folder:
                _, _, stderr, bar = await self.run_cli(
                    folder, case_id=self.data["cases"][0]["id"], no_progress=no_progress, terminal=terminal)
            self.assertEqual(stderr, "")
            self.assertTrue(bar.disabled)
            self.assertTrue(bar.closed)

    async def test_startup_failure_closes_bar_without_advancing(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                await self.run_cli(folder, backend=ProgressBackend(startup_error=True))
            self.assertFalse((Path(folder) / "raw.jsonl").exists())
        self.assertTrue(self.bars[0].closed)
        self.assertEqual(self.bars[0].n, 0)

    async def test_cancellation_closes_bar_without_completing_current_case(self):
        backend = ProgressBackend(cancel=True)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(asyncio.CancelledError):
                await self.run_cli(folder, backend=backend)
        self.assertTrue(backend.closed)
        self.assertTrue(self.bars[0].closed)
        self.assertEqual(self.bars[0].n, 0)


if __name__ == "__main__":
    unittest.main()
