"""전시실 검색 범위·소속·취소를 외부 서버와 모델 호출 없이 검증합니다."""

import asyncio
import json
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from glance_core.rag.adapters import QdrantBM25Store, QdrantDenseStore, QdrantRoomScopeResolver
from glance_core.rag.config import RagSettings
from glance_core.rag.llm import PromptAnswerGenerator
from glance_core.rag.retriever import ConfigurableRetriever, StaticArtworkResolver
from glance_core.rag.schemas import (
    ExhibitionRoom, RagAdapterError, RagRequest, RetrievalResult,
    RetrievalScope, RetrievalStatus,
)
from glance_core.rag.service import RagService
from glance_core.rag.tests.fakes import FakeGenerator, FakeRetriever, FakeTextModel, make_context, make_evidence


ROOM = ExhibitionRoom("중·근세관", "고려1")
OTHER_ROOM = ExhibitionRoom("중·근세관", "고려2")
OTHER_GALLERY = ExhibitionRoom("선사·고대관", "고려1")


def location_point(record="record-current", *, rooms=(ROOM,), doc_type="exhibit"):
    return {"payload": {"doc_type": doc_type, "metadata": {
        "record_ids": [record], "rooms": [asdict(room) for room in rooms],
    }}}


def evidence(record="record-neighbor", *, rooms=(ROOM,), chunk="chunk-neighbor"):
    return replace(make_evidence(chunk, record), rooms=rooms)


async def collect(service):
    return [event async for event in service.stream_answer(make_context("core-artwork"), "어떤 특징이 있나요?")]


class RoomScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = RetrievalScope("core-artwork", ("record-current",))

    def client(self, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        return client

    def resolver(self, points, next_offset=None):
        def handle(request):
            return httpx.Response(200, json={"result": {
                "points": points, "next_page_offset": next_offset,
            }})
        return QdrantRoomScopeResolver(RagSettings(), self.client(handle))

    async def test_resolver_reads_all_exhibit_pages_and_preserves_current_mapping(self):
        requests = []
        initial = replace(self.scope, record_ids=("record-current", "record-alias"))

        def handle(request):
            body = json.loads(request.content)
            requests.append(body)
            self.assertTrue(request.url.path.endswith("/points/scroll"))
            self.assertIn({"key": "doc_type", "match": {"value": "exhibit"}}, body["filter"]["must"])
            self.assertIn({"key": "metadata.record_ids", "match": {
                "any": ["record-current", "record-alias"],
            }}, body["filter"]["must"])
            self.assertFalse(body["with_vector"])
            if "offset" not in body:
                return httpx.Response(200, json={"result": {
                    "points": [location_point()], "next_page_offset": "page-2",
                }})
            self.assertEqual(body["offset"], "page-2")
            return httpx.Response(200, json={"result": {
                "points": [location_point("record-alias")], "next_page_offset": None,
            }})

        resolved = await QdrantRoomScopeResolver(RagSettings(), self.client(handle)).resolve(initial)
        self.assertEqual(resolved, replace(initial, room=ROOM))
        self.assertIsNone(initial.room)
        self.assertEqual(len(requests), 2)

    async def test_resolver_rejects_missing_ambiguous_or_out_of_scope_location_data(self):
        wrong_format = location_point()
        wrong_format["payload"]["metadata"]["rooms"] = [{"gallery": ROOM.gallery}]
        missing_records = location_point()
        missing_records["payload"]["metadata"]["record_ids"] = []
        cases = {
            "no current exhibit": [],
            "missing room": [location_point(rooms=())],
            "two locations": [location_point(rooms=(ROOM, OTHER_ROOM))],
            "conflicting chunks": [location_point(), location_point(rooms=(OTHER_ROOM,))],
            "background cannot define current location": [location_point(doc_type="background")],
            "unrelated exhibit cannot define location": [location_point("record-neighbor")],
            "malformed room": [wrong_format],
            "missing record ids": [missing_records],
        }
        for label, points in cases.items():
            with self.subTest(case=label), self.assertRaises(RagAdapterError):
                await self.resolver(points).resolve(self.scope)

    async def test_resolver_requires_every_mapped_record_to_be_present(self):
        scope = replace(self.scope, record_ids=("record-current", "record-missing"))
        with self.assertRaises(RagAdapterError):
            await self.resolver([location_point()]).resolve(scope)

    async def test_resolver_rejects_location_conflict_found_on_later_page(self):
        def handle(request):
            later = "offset" in json.loads(request.content)
            return httpx.Response(200, json={"result": {
                "points": [location_point(rooms=(OTHER_ROOM,) if later else (ROOM,))],
                "next_page_offset": None if later else "page-2",
            }})

        with self.assertRaises(RagAdapterError):
            await QdrantRoomScopeResolver(RagSettings(), self.client(handle)).resolve(self.scope)

    async def test_resolver_rejects_repeated_or_nonadvancing_pages(self):
        for points in ([location_point()], []):
            with self.subTest(points=bool(points)), self.assertRaises(RagAdapterError):
                await self.resolver(points, next_offset="repeated-page").resolve(self.scope)

    async def test_searches_use_one_nested_gallery_room_pair_and_require_resolved_room(self):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"result": {"points": []}})

        client = self.client(handle)
        settings = RagSettings()
        stores = (
            (QdrantDenseStore(settings, client), [1.0, 0.0]),
            (QdrantBM25Store(settings, client, lexical_processor=SimpleNamespace(
                query_text_async=AsyncMock(return_value="상감"))), "상감"),
        )
        for store, query in stores:
            with self.subTest(store=type(store).__name__):
                with self.assertRaises(RagAdapterError):
                    await store.search(query, self.scope, 5)
                await store.search(query, replace(self.scope, room=ROOM), 5)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["filter"], requests[1]["filter"])
        nested = requests[0]["filter"]["must"][0]["nested"]
        self.assertEqual(nested["key"], "metadata.rooms")
        self.assertEqual(nested["filter"]["must"], [
            {"key": "gallery", "match": {"value": ROOM.gallery}},
            {"key": "room", "match": {"value": ROOM.room}},
        ])
        self.assertNotIn("metadata.record_ids", json.dumps(requests[0]["filter"]))

    async def test_same_room_neighbor_is_accepted_but_cross_room_and_cross_array_are_rejected(self):
        scope = replace(self.scope, room=ROOM)
        neighbor = evidence()
        self.assertTrue(scope.accepts(neighbor))
        store = SimpleNamespace(search=AsyncMock(return_value=[neighbor]))
        retriever = ConfigurableRetriever(RagSettings(retrieval_mode="bm25"), bm25_store=store)
        self.assertEqual(await retriever.retrieve("상감", scope), (neighbor,))
        invalid_rooms = ((OTHER_ROOM,), (OTHER_GALLERY,), (OTHER_ROOM, OTHER_GALLERY), ())
        for rooms in invalid_rooms:
            # 현재 작품 ID를 주장하더라도 위치가 검색 범위와 다르면 허용하지 않습니다.
            invalid = evidence("record-current", rooms=rooms)
            with self.subTest(rooms=rooms):
                self.assertFalse(scope.accepts(invalid))
                store.search.return_value = [invalid]
                with self.assertRaises(RagAdapterError):
                    await retriever.retrieve("상감", scope)

    async def test_linked_document_listing_remains_record_scoped(self):
        bodies = []

        def handle(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"result": {"points": [], "next_page_offset": None}})

        store = QdrantDenseStore(RagSettings(), self.client(handle))
        await store.list_documents(replace(self.scope, room=ROOM))
        self.assertEqual(bodies[0]["filter"], {"must": [{
            "key": "metadata.record_ids", "match": {"any": ["record-current"]},
        }]})


class RoomServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = RetrievalScope("core-artwork", ("record-current",), room=ROOM)
        self.generator = FakeGenerator()
        self.retriever = FakeRetriever([evidence()])

    def service(self, room_resolver, *, timeout=30):
        return RagService(
            RagSettings(retrieval_policy="always", rewrite_mode="off", timeout_seconds=timeout),
            resolver=StaticArtworkResolver({"core-artwork": ("record-current",)}),
            room_resolver=room_resolver, retriever=self.retriever, generator=self.generator,
        )

    async def test_service_accepts_neighbor_and_preserves_original_record_ids_in_result(self):
        resolver = SimpleNamespace(resolve=AsyncMock(return_value=self.scope))
        await collect(self.service(resolver))
        resolver.resolve.assert_awaited_once_with(RetrievalScope("core-artwork", ("record-current",)))
        self.assertIs(self.retriever.calls[0][1], self.scope)
        result = self.generator.calls[0][1]
        self.assertEqual(result.status, RetrievalStatus.FOUND)
        self.assertEqual(result.scope.record_ids, ("record-current",))
        self.assertEqual(result.evidence[0].record_ids, ("record-neighbor",))

    async def test_service_rejects_custom_retriever_scope_leak_before_generation(self):
        self.retriever.evidence = (evidence("record-current", rooms=(OTHER_ROOM,)),)
        resolver = SimpleNamespace(resolve=AsyncMock(return_value=self.scope))
        with self.assertRaises(RagAdapterError):
            await collect(self.service(resolver))
        self.assertFalse(self.generator.calls)

    async def test_room_resolver_cannot_change_current_artwork_or_record_mapping(self):
        for resolved in (
            replace(self.scope, artwork_id="other-artwork"),
            replace(self.scope, record_ids=("record-neighbor",)),
            replace(self.scope, room=None),
        ):
            with self.subTest(scope=resolved), self.assertRaises(RagAdapterError):
                await collect(self.service(SimpleNamespace(resolve=AsyncMock(return_value=resolved))))
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)

    async def test_cancelling_room_lookup_prevents_retrieval_and_generation(self):
        started, stopped = asyncio.Event(), asyncio.Event()

        async def resolve(scope):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        task = asyncio.create_task(collect(self.service(SimpleNamespace(resolve=resolve))))
        try:
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)

    async def test_room_lookup_timeout_prevents_retrieval_and_generation(self):
        stopped = asyncio.Event()

        async def resolve(scope):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        guard = asyncio.timeout(1)
        with self.assertRaises(TimeoutError):
            async with guard:
                await collect(self.service(SimpleNamespace(resolve=resolve), timeout=0.01))
        self.assertFalse(guard.expired(), "테스트 보호 timeout보다 서비스의 검색 timeout이 먼저 적용되어야 합니다")
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.retriever.calls)
        self.assertFalse(self.generator.calls)

    async def test_prompt_attribution_uses_kb_record_ids_not_core_artwork_id(self):
        model = FakeTextModel()
        request = RagRequest.from_core(make_context("core-artwork"), "무엇이 다른가요?")
        current = evidence("record-current", chunk="current")
        neighbor = evidence("core-artwork", chunk="neighbor")
        result = RetrievalResult(RetrievalStatus.FOUND, (current, neighbor), scope=self.scope)
        generator = PromptAnswerGenerator(model)
        text = [part async for part in generator.stream(request, result)]
        self.assertTrue(text)
        data = json.loads(model.calls[0][1])
        self.assertEqual(data["artwork"]["id"], "core-artwork")
        self.assertEqual(data["retrieval"]["scope"]["record_ids"], ["record-current"])
        self.assertTrue(data["evidence"][0]["linked_to_current_artwork"])
        self.assertFalse(data["evidence"][1]["linked_to_current_artwork"])
        self.assertEqual(data["evidence"][0]["rooms"], [asdict(ROOM)])
        self.assertEqual(data["evidence"][1]["record_ids"], ["core-artwork"])


if __name__ == "__main__":
    unittest.main()
