import json
import unittest

import httpx
from glance_core.rag.evaluation.rerank_replay import MODEL, rerank


class CohereReplayTests(unittest.TestCase):
    def setUp(self):
        self.chunks = [{"chunk_id": key, "title": key, "text": "본문", "grade": 1} for key in ("a", "b")]

    def replay(self, indices):
        def respond(request):
            self.assertEqual(json.loads(request.content), {
                "model": MODEL, "query": "검색어", "top_n": 2, "documents": ["a\n본문", "b\n본문"],
            })
            return httpx.Response(200, json={"results": [{"index": i} for i in indices]})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            return rerank(client, "검색어", self.chunks)

    def test_maps_indices_to_original_evidence(self):
        self.assertEqual(self.replay([1, 0]), list(reversed(self.chunks)))

    def test_rejects_invalid_or_incomplete_indices(self):
        for indices in ([0, 0], [0, 2], [-1, 0], [0], [False, 1]):
            with self.subTest(indices=indices), self.assertRaises(ValueError):
                self.replay(indices)
