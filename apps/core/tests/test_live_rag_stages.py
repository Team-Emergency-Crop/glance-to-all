"""RAG 단계 시간이 실제 턴 task 구조에서 자기 턴의 /live timings에만 들어가는지 확인한다. 네트워크는 쓰지 않는다."""

import asyncio
import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from glance.v1 import common_pb2

from glance_core.main import app
from glance_core.orchestration import live_state
from glance_core.orchestration.live_state import (
    MAX_STAGE_TURNS,
    LiveRagTurns,
    LiveStore,
    observe_rag_stage,
)
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.voice_turn import run_auto_turn, run_transcribed_turn
from glance_core.rag.config import RagSettings
from glance_core.rag.retriever import StaticArtworkResolver
from glance_core.rag.schemas import Decision, Evidence
from glance_core.rag.service import RagService
from test_voice_turn import FakeVoice

STAGE_KEYS = {"rag_decision_ms", "rag_rewrite_ms", "rag_retrieval_ms", "rag_generation_ms"}


def stage_timings(timings):
    return {key: value for key, value in timings.items() if key in STAGE_KEYS}


class Adapters:
    """질문마다 정한 시간만큼 걸리는 판단·재작성·검색·생성 대역. 네 단계 모두 실행된다."""

    def __init__(self, delays):
        self.delays = delays

    async def _wait(self, text):
        await asyncio.sleep(next(delay for name, delay in self.delays.items() if name in text))

    async def decide(self, request):
        await self._wait(request.question)
        return Decision(needs_retrieval=True, needs_rewrite=True)

    async def rewrite(self, request):
        await self._wait(request.question)
        return request.question

    async def retrieve(self, query, scope, *, rerank_enabled=False):
        await self._wait(query)
        return (Evidence("c1", "d1", "설명", "청자", "exhibit", "박물관", None, ("r1",)),)

    async def stream(self, request, retrieval):
        await self._wait(request.question)
        yield "고려 시대의 청자 기와입니다. "
        yield "지붕을 덮는 데 썼습니다."


def service(adapters, **options):
    return RagService(
        RagSettings(rerank_enabled=False), resolver=StaticArtworkResolver({"art-1": ("r1",)}),
        retriever=adapters, generator=adapters, decision_model=adapters, rewriter=adapters,
        observer=observe_rag_stage, **options,
    )


class TurnStageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = LiveStore()
        self.enterContext(patch.object(live_state, "live_store", self.store))
        self.enterContext(patch("glance_core.orchestration.voice_turn.live_store", self.store))
        self.sessions = SessionStore()

    def turn(self):
        session = self.sessions.create()
        session.artwork.current = common_pb2.ArtworkRef(artwork_id="art-1", title="청자")
        return session, session.start_turn()

    async def send(self, _):
        pass

    def ask(self, session, turn_id, question, rag):
        return asyncio.create_task(
            run_transcribed_turn(session, turn_id, question, FakeVoice(), rag, self.send, self.send)
        )

    async def test_concurrent_turns_do_not_mix(self):
        rag = LiveRagTurns(service(Adapters({"빠른": 0.02, "느린": 0.2})))
        slow, fast = self.turn(), self.turn()
        await asyncio.gather(self.ask(*slow, "느린 질문", rag), self.ask(*fast, "빠른 질문", rag))
        slow_ms = self.store.rag_stages[(slow[0].session_id, slow[1])]
        fast_ms = self.store.rag_stages[(fast[0].session_id, fast[1])]
        self.assertEqual((set(slow_ms), set(fast_ms)), (STAGE_KEYS, STAGE_KEYS))
        # 타이머 해상도를 감안한 경계. 두 턴의 대기 시간은 10배 차이다.
        self.assertTrue(all(value >= 150 for value in slow_ms.values()), slow_ms)
        self.assertTrue(all(value < 150 for value in fast_ms.values()), fast_ms)

    async def test_live_turn_keeps_stages_beside_server_and_client_timings(self):
        rag = LiveRagTurns(service(Adapters({"질문": 0})))
        session, turn_id = self.turn()
        await self.ask(session, turn_id, "질문", rag)
        (turn,) = self.store.turns
        self.assertEqual(set(stage_timings(turn.timings)), STAGE_KEYS)
        self.assertLessEqual({"rag_first_text_ms", "tts_ms", "server_elapsed_ms"}, set(turn.timings))
        before = dict(turn.timings)
        self.store.record_client_metrics(session.session_id, turn_id, {"stop_to_submit_ms": 5})
        self.store.record_rag_stage(session.session_id, turn_id, "rag_generation_ms", 7)
        self.assertEqual(turn.timings, {**before, "stop_to_submit_ms": 5.0, "rag_generation_ms": 7.0})

    async def test_precomputed_intro_records_no_stage(self):
        intro = SimpleNamespace(text="준비된 원고입니다.", sources=(), display_summary=None,
                                intro_version="1", kb_version="1")
        rag = service(Adapters({"": 0}), intro_store=SimpleNamespace(get=lambda artwork_id, language: intro))
        session, turn_id = self.turn()
        await run_auto_turn(session, turn_id, FakeVoice(), LiveRagTurns(rag), self.send, self.send)
        (turn,) = self.store.turns
        self.assertEqual((turn.status, stage_timings(turn.timings)), ("completed", {}))
        self.assertEqual(self.store.rag_stages, {})

    async def test_cancelled_stage_is_not_recorded(self):
        rag = LiveRagTurns(service(Adapters({"질문": 30})))
        task = self.ask(*self.turn(), "질문", rag)
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.store.rag_stages, {})

    async def test_observer_failure_does_not_reach_the_voice_turn(self):
        rag = LiveRagTurns(service(Adapters({"질문": 0})))
        session, turn_id = self.turn()
        with patch.object(self.store, "record_rag_stage", side_effect=RuntimeError("x")), \
                self.assertLogs(live_state.logger, "WARNING"):
            outcome = await self.ask(session, turn_id, "질문", rag)
        self.assertEqual(outcome.value, "completed")


class ObserverAndStoreTest(unittest.TestCase):
    def test_ignores_other_events_and_calls_outside_a_turn(self):
        store = LiveStore()
        done = {"stage": "retrieval", "status": "completed", "duration_ms": 1.0}
        with patch.object(live_state, "live_store", store):
            observe_rag_stage("stage_finished", done)  # 턴 밖
            for kind, data in (("prompt", {}), ("stage_finished", {**done, "stage": "embedding"}),
                               ("stage_finished", {**done, "status": "error"})):
                observe_rag_stage(kind, data)
        self.assertEqual(store.rag_stages, {})

    def test_pending_stages_are_bounded_and_do_not_create_turns(self):
        store = LiveStore()
        for number in range(MAX_STAGE_TURNS + 3):
            store.record_rag_stage("S", f"T{number}", "rag_decision_ms", 1)
        self.assertEqual((len(store.rag_stages), len(store.turns), store.session_id), (MAX_STAGE_TURNS, 0, None))
        self.assertNotIn(("S", "T0"), store.rag_stages)


class LifespanSwitchTest(unittest.TestCase):
    def test_env_switch_controls_observer_and_wrapper(self):
        calls = []
        rag = object()

        @asynccontextmanager
        async def fake_open_rag(mapping, *, observer=None):
            calls.append(observer)
            yield rag

        for value, enabled in ((None, True), ("", True), ("1", True), ("0", False), (" False ", False), ("off", False)):
            env = {"TURN_RECORD_DB": "", "VISION_FAKE": "1"}
            if value is not None:
                env["LIVE_RAG_STAGES"] = value
            with self.subTest(value=value), patch.dict(os.environ, env), patch("glance_core.main.open_rag", fake_open_rag):
                if value is None:
                    os.environ.pop("LIVE_RAG_STAGES", None)
                with TestClient(app):
                    self.assertIs(calls[-1], observe_rag_stage if enabled else None)
                    self.assertIs(app.state.rag.rag if enabled else app.state.rag, rag)


if __name__ == "__main__":
    unittest.main()
