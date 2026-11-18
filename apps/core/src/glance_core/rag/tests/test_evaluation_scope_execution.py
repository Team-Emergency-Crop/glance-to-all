"""Scope is a controlled runtime parameter; checks use only local HTTP doubles."""

import asyncio
import copy
import io
import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from glance_core.rag.config import RagSettings, SearchScope
from glance_core.rag.evaluation.__main__ import execute, parser
from glance_core.rag.evaluation.queries import load_query_replay
from glance_core.rag.evaluation.runner import LiveBackend, run_case, run_suite
from glance_core.rag.schemas import Evidence, ExhibitionRoom, RetrievalResult, RetrievalScope, RetrievalStatus
from glance_core.rag.tests.test_adapters import payload, settings
from glance_core.rag.tests.test_evaluation_chunk_execution import (
    CaptureBackend, case_fixture, dataset_fixture,
)


ROOM = {"gallery": "current gallery", "room": "current room"}
OTHER_ROOM = {"gallery": "other gallery", "room": "other room"}


async def tokenize(query):
    return query


def scope_fixture():
    case = case_fixture()
    case.update(artwork_id="record-1", room=ROOM)
    current = payload("current", record_id="record-1")
    current["metadata"]["rooms"] = [ROOM]
    return case, current


class ScopeBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_scopes_and_three_methods_use_expected_filters(self):
        for scope in ("room", "corpus"):
            for method in ("dense", "bm25", "hybrid"):
                with self.subTest(scope=scope, method=method):
                    case, current = scope_fixture()
                    data = dataset_fixture([case])
                    neighbor = payload("neighbor", record_id="record-other")
                    neighbor["metadata"]["rooms"] = [ROOM if scope == "room" else OTHER_ROOM]
                    corpus = {c["chunk_id"]: c for c in (current, neighbor)}
                    requests = []

                    def handle(request):
                        body = json.loads(request.content)
                        requests.append((request.url.path, body))
                        self.assertNotIn("DO NOT SEND", json.dumps(body))
                        if request.url.path == "/v1/embeddings":
                            self.assertEqual(body["input"], [case["question"]])
                            return httpx.Response(200, json={"model": "text-embedding-3-small",
                                                           "data": [{"index": 0, "embedding": [1, 0]}]})
                        if request.url.path.endswith("/points/scroll"):
                            self.assertEqual(scope, "room", "Corpus search must not resolve a room")
                            return httpx.Response(200, json={"result": {"points": [{"payload": current}],
                                                                       "next_page_offset": None}})
                        if request.url.path.endswith("/points/query"):
                            self.assertEqual(body["limit"], 20)
                            if scope == "room":
                                must = body["filter"]["must"][0]["nested"]["filter"]["must"]
                                self.assertEqual(must, [{"key": "gallery", "match": {"value": ROOM["gallery"]}},
                                                        {"key": "room", "match": {"value": ROOM["room"]}}])
                            else:
                                self.assertNotIn("filter", body)
                            return httpx.Response(200, json={"result": {"points": [{"payload": neighbor, "score": .8}]}})
                        self.fail("Unexpected endpoint: " + request.url.path)

                    config = settings(search_scope=scope, retrieval_mode=method, rewrite_mode="off")
                    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                        backend = LiveBackend(config, data, corpus, "retrieval", client=client)
                        backend.lexical = SimpleNamespace(query_text_async=tokenize)
                        row = await run_case(data, case, backend, mode="retrieval")
                    self.assertEqual(row["status"], "completed", row)
                    self.assertEqual(row["retrieval_status"], "found")
                    self.assertEqual(row["search_scope"], scope)
                    self.assertEqual(tuple(row["candidates"][0]["record_ids"]), ("record-other",))
                    self.assertEqual(row["history"], case["history"])
                    self.assertEqual(len([p for p, _ in requests if p.endswith("/points/query")]),
                                     2 if method == "hybrid" else 1)
                    self.assertEqual(len([p for p, _ in requests if p.endswith("/points/scroll")]),
                                     1 if scope == "room" else 0)
                    self.assertFalse(any(p.endswith("/responses") for p, _ in requests))

    def test_corpus_accepts_other_rooms_but_never_tampered_metadata(self):
        case, current = scope_fixture()
        foreign = payload("foreign", record_id="record-other")
        foreign["metadata"]["rooms"] = [OTHER_ROOM]
        corpus = {c["chunk_id"]: c for c in (current, foreign)}
        row = asdict(Evidence.from_payload(foreign, .5))
        backend = LiveBackend(settings(search_scope="corpus"), dataset_fixture([case]), corpus, "retrieval")
        backend._validate_evidence([row], case)
        changed = copy.deepcopy(row)
        changed["rooms"] = [ROOM]
        with self.assertRaises(ValueError):
            backend._validate_evidence([changed], case)
        room_backend = LiveBackend(settings(search_scope="room"), dataset_fixture([case]), corpus, "retrieval")
        with self.assertRaises(ValueError):
            room_backend._validate_evidence([row], case)

    async def test_dialogue_corpus_preserves_context_without_room_requirement(self):
        case, current = scope_fixture()
        foreign = payload("foreign", record_id="record-other")
        foreign["metadata"]["rooms"] = [OTHER_ROOM]
        evidence = Evidence.from_payload(foreign, .9)
        captured = []

        def factory(config, **kwargs):
            observer = kwargs["observer"]
            async def retrieve(request):
                captured.append(request)
                observer("retrieval_candidates", {"candidates": [asdict(evidence)]})
                return RetrievalResult(RetrievalStatus.FOUND, (evidence,),
                    scope=RetrievalScope(case["artwork_id"], (case["artwork_id"],), search_scope="corpus"))
            return SimpleNamespace(retrieve=retrieve)

        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: self.fail("Network request"))) as client:
            backend = LiveBackend(settings(search_scope="corpus", retrieval_mode="dense"),
                                  dataset_fixture([case]), {foreign["chunk_id"]: foreign}, "dialogue", client=client)
            with patch("glance_core.rag.evaluation.runner.build_retrieval_workflow", side_effect=factory):
                row = await run_case(dataset_fixture([case]), case, backend, mode="dialogue")
        self.assertEqual(row["status"], "completed", row)
        self.assertEqual(captured[0].artwork_id, case["artwork_id"])
        self.assertEqual(captured[0].recent_dialogue[0].text, case["history"][0]["content"])


class ScopeReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_identical_prepared_query_can_be_replayed_in_another_scope(self):
        data = dataset_fixture()
        original = copy.deepcopy(data)
        source = io.StringIO()
        await run_suite(data, data["cases"], CaptureBackend(rewrite=True), source,
                        mode="dialogue", settings=RagSettings(retrieval_policy="always", rewrite_mode="always", search_scope="room"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "source.jsonl"
            path.write_text(source.getvalue(), encoding="utf-8")
            queries, provenance = load_query_replay(path, data, data["cases"])
            replayed, backend = io.StringIO(), CaptureBackend()
            await run_suite(data, data["cases"], backend, replayed, mode="retrieval",
                            settings=RagSettings(retrieval_policy="always", rewrite_mode="off", search_scope="corpus"),
                            query_replay=queries, query_source=provenance)
        rows = [json.loads(line) for line in replayed.getvalue().splitlines()]
        self.assertEqual(rows[0]["search_scope"], "corpus")
        self.assertEqual(rows[0]["settings"]["search_scope"], "corpus")
        self.assertEqual(rows[0]["query_source"]["settings"]["search_scope"], "room")
        self.assertEqual(rows[1]["search_scope"], "corpus")
        self.assertEqual(backend.calls[0][1], "문맥으로 확정한 검색어")
        self.assertEqual(data, original)


class ScopeCliTests(unittest.IsolatedAsyncioTestCase):
    def test_parser_defaults_to_room_and_accepts_corpus(self):
        self.assertEqual(parser().parse_args(["validate"] ).search_scope, "room")
        args = parser().parse_args(["run", "--mode", "retrieval", "--search-scope", "corpus", "--output", "new.jsonl"])
        self.assertEqual(args.search_scope, "corpus")

    async def test_explicit_scope_overrides_environment_before_backend(self):
        class StopBeforeNetwork(RuntimeError):
            pass
        with tempfile.TemporaryDirectory() as folder:
            for selected, environment in (("room", "corpus"), ("corpus", "room")):
                with self.subTest(selected=selected):
                    args = parser().parse_args(["run", "--mode", "retrieval", "--search-scope", selected,
                                               "--output", str(Path(folder) / "run.jsonl")])
                    with patch("glance_core.rag.evaluation.__main__.RagSettings.from_env",
                               return_value=RagSettings(search_scope=environment)), \
                         patch("glance_core.rag.evaluation.__main__.LiveBackend", side_effect=StopBeforeNetwork) as backend:
                        with self.assertRaises(StopBeforeNetwork):
                            await execute(args, dataset_fixture(), {})
                    self.assertEqual(backend.call_args.args[0].search_scope.value, selected)

    async def test_legacy_corpus_rejected_before_settings_or_output(self):
        data = dataset_fixture()
        data["schema_version"] = "gta-evaluation-cases-v1"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "run.jsonl"
            args = parser().parse_args(["run", "--mode", "retrieval", "--search-scope", "corpus", "--output", str(path)])
            with patch("glance_core.rag.evaluation.__main__.RagSettings.from_env", side_effect=AssertionError("settings")):
                with self.assertRaises(ValueError):
                    await execute(args, data, {})
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
