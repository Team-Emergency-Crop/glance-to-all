"""명시적으로 켠 경우만 실제 Qdrant 1.20의 BM25를 검사합니다. 외부 모델 API는 호출하지 않습니다."""

import hashlib
import os
import unittest
from dataclasses import replace
from uuid import uuid4

import httpx

from glance_core.rag.adapters import QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from glance_core.rag.config import RagSettings
from glance_core.rag.lexical import (
    BM25_CONTRACT_KEY, BM25_FIELD, BM25_INDEX_SCHEMA, KiwiTextProcessor, get_bm25_contract,
)
from glance_core.rag.retriever import ConfigurableRetriever
from glance_core.rag.schemas import ExhibitionRoom, RagAdapterError, RetrievalScope


@unittest.skipUnless(os.environ.get("RAG_RUN_BM25_LIVE_TESTS") == "1", "실제 Qdrant 검사 별도 실행")
class NativeBM25LiveTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = "rag_bm25_test_" + uuid4().hex
        self.url = os.environ.get("RAG_BM25_TEST_URL", "http://localhost:6333").rstrip("/")
        self.client = httpx.AsyncClient(timeout=30)
        self.addAsyncCleanup(self.client.aclose)
        self.settings = RagSettings(qdrant_url=self.url, qdrant_collection=self.collection,
                                    embedding_dimensions=2)
        self.processor = KiwiTextProcessor()
        dense_contract = {"embedding_model": "text-embedding-3-small", "dimensions": 2,
                          "distance": "Cosine", "indexing_version": "rag-indexing-v1"}
        self.metadata = {"glance_index": dense_contract, BM25_CONTRACT_KEY: get_bm25_contract(),
                         "glance_bm25_corpus": {"chunks_sha256": "0" * 64,
                             "embeddings_sha256": "1" * 64, "point_count": 3, "status": "building"}}
        response = await self.client.put(self.url + "/collections/" + self.collection, json={
            "vectors": {"size": 2, "distance": "Cosine"},
            "metadata": self.metadata,
        })
        response.raise_for_status()
        self.addAsyncCleanup(self._delete_collection)
        response = await self.client.put(self.url + "/collections/" + self.collection + "/index?wait=true",
                                        json={"field_name": BM25_FIELD, "field_schema": BM25_INDEX_SCHEMA})
        response.raise_for_status()
        self.inkstone_source = "脚 13本中 1本缺失. (脚數 13個中 1個缺)"
        self.jug_room = {"gallery": "중·근세관", "room": "고려1"}
        self.inkstone_room = {"gallery": "중·근세관", "room": "고려2"}
        definitions = [
            ("jug", "760_50001", "청자 새모양 주자", "색이 다른 흙을 메워 상감 무늬를 만들었습니다.", "description", self.jug_room),
            ("foreign", "other-artwork", "다른 작품", "상감 무늬 상감 장식 상감 기법", "description", self.inkstone_room),
            ("inkstone", "760_26990", "벼루", self.inkstone_source, "collection_description", self.inkstone_room),
        ]
        points = []
        for key, record, title, text, suffix, room in definitions:
            payload = {"chunk_id": "chunk-" + key, "parent_doc_id": f"exhibit:{record}:{suffix}",
                       "title": title, "text": text, "doc_type": "exhibit", "chunk_index": 0,
                       "text_hash": hashlib.sha256(text.encode()).hexdigest(),
                       "metadata": {"record_ids": [record], "source": "박물관", "source_url": None,
                                    "rooms": [room]}}
            points.append({"id": str(uuid4()), "vector": [1, 0],
                           "payload": self.processor.enrich_payload(payload)})
        response = await self.client.put(self.url + "/collections/" + self.collection + "/points?wait=true",
                                        json={"points": points})
        response.raise_for_status()
        self.store = QdrantBM25Store(self.settings, self.client, lexical_processor=self.processor)
        with self.assertRaises(RagAdapterError):
            await self.store.check_collection()
        self.metadata["glance_bm25_corpus"]["status"] = "ready"
        response = await self.client.patch(self.url + "/collections/" + self.collection,
                                          json={"metadata": self.metadata})
        response.raise_for_status()
        resolver = QdrantRoomScopeResolver(self.settings, self.client)
        self.jug_scope = await resolver.resolve(RetrievalScope("760_50001", ("760_50001",)))
        self.inkstone_scope = await resolver.resolve(RetrievalScope("760_26990", ("760_26990",)))
        self.assertEqual(self.jug_scope.room, ExhibitionRoom(**self.jug_room))
        self.assertEqual(self.inkstone_scope.room, ExhibitionRoom(**self.inkstone_room))

    async def _delete_collection(self):
        response = await self.client.delete(self.url + "/collections/" + self.collection)
        response.raise_for_status()

    async def test_native_bm25_filters_before_top_k_without_embedding_api_key(self):
        info = await self.store.check_collection()
        self.assertEqual(info["points_count"], 3)
        self.assertFalse(self.settings.embedding_api_key)
        rows = await self.store.search("상감 무늬", self.jug_scope, 1)
        self.assertEqual([row.chunk_id for row in rows], ["chunk-jug"])
        self.assertEqual(rows[0].record_ids, ("760_50001",))
        self.assertEqual(await self.store.search("xyzunmatchedterm", self.jug_scope, 5), [])

    async def test_reviewed_korean_projection_retrieves_original_hanja_evidence(self):
        rows = await self.store.search("다리 결손", self.inkstone_scope, 5)
        self.assertEqual([row.chunk_id for row in rows], ["chunk-inkstone"])
        self.assertEqual(rows[0].text, self.inkstone_source)

    async def test_bm25_and_hybrid_keep_one_copy_of_the_same_chunk(self):
        class QueryVector:
            def __init__(self):
                self.calls = 0

            async def embed(self, query):
                self.calls += 1
                return [1, 0]

        embedder = QueryVector()
        scope = self.jug_scope
        for mode in ("bm25", "hybrid"):
            retriever = ConfigurableRetriever(replace(self.settings, retrieval_mode=mode),
                embedder=embedder, dense_store=QdrantDenseStore(self.settings, self.client), bm25_store=self.store)
            rows = await retriever.retrieve("상감", scope)
            self.assertEqual([row.chunk_id for row in rows], ["chunk-jug"])
            self.assertEqual(embedder.calls, 0 if mode == "bm25" else 1)

    async def test_room_filters_allow_neighbors_and_reject_cross_array_matches_before_top_k(self):
        query = "roomscoperegression"
        other_gallery = {"gallery": "다른 전시관", "room": "고려1"}
        definitions = [
            ("neighbor", [self.jug_room], [0.6, 0.8], query + " 전시실에서 함께 소개하는 다른 전시품입니다."),
            ("other-room", [self.inkstone_room], [0, 1], " ".join([query] * 20)),
            ("other-gallery", [other_gallery], [0, 1], " ".join([query] * 20)),
            # 전시관과 전시실이 서로 다른 원소에서 일치해도 같은 전시실은 아닙니다.
            ("cross-array", [self.inkstone_room, other_gallery], [0, 1], " ".join([query] * 20)),
        ]
        points = []
        for key, rooms, vector, text in definitions:
            record = "room-test-" + key
            payload = {"chunk_id": "chunk-" + key, "parent_doc_id": f"exhibit:{record}:description",
                       "title": "전시실 검색 검증", "text": text, "doc_type": "exhibit", "chunk_index": 0,
                       "text_hash": hashlib.sha256(text.encode()).hexdigest(),
                       "metadata": {"record_ids": [record], "source": "박물관", "source_url": None,
                                    "rooms": rooms}}
            points.append({"id": str(uuid4()), "vector": vector,
                           "payload": self.processor.enrich_payload(payload)})
        response = await self.client.put(self.url + "/collections/" + self.collection + "/points?wait=true",
                                        json={"points": points})
        response.raise_for_status()
        self.metadata["glance_bm25_corpus"]["point_count"] += len(points)
        response = await self.client.patch(self.url + "/collections/" + self.collection,
                                          json={"metadata": self.metadata})
        response.raise_for_status()

        excluded = {"chunk-other-room", "chunk-other-gallery", "chunk-cross-array"}
        dense = QdrantDenseStore(self.settings, self.client)
        for mode in ("dense", "bm25"):
            with self.subTest(mode=mode):
                body = {"limit": 1, "with_payload": True, "with_vector": False}
                if mode == "dense":
                    body["query"] = [0, 1]
                else:
                    body["query"] = {"text": self.processor.query_text(query)}
                    body["using"] = BM25_FIELD
                # 필터가 없다면 범위 밖 문서가 1위인 조건에서 필터 적용 순서를 검증합니다.
                response = await self.client.post(self.url + "/collections/" + self.collection + "/points/query",
                                                 json=body)
                response.raise_for_status()
                self.assertIn(response.json()["result"]["points"][0]["payload"]["chunk_id"], excluded)
                if mode == "dense":
                    top = await dense.search([0, 1], self.jug_scope, 1)
                    all_rows = await dense.search([0, 1], self.jug_scope, 20)
                else:
                    top = await self.store.search(query, self.jug_scope, 1)
                    all_rows = await self.store.search(query, self.jug_scope, 20)
                self.assertEqual([row.chunk_id for row in top], ["chunk-neighbor"])
                self.assertEqual(top[0].record_ids, ("room-test-neighbor",))
                self.assertFalse(set(self.jug_scope.record_ids).intersection(top[0].record_ids))
                self.assertTrue(all(self.jug_scope.accepts(row) for row in all_rows))
                self.assertFalse(excluded.intersection(row.chunk_id for row in all_rows))


if __name__ == "__main__":
    unittest.main()
