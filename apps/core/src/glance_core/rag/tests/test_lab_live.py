"""명시적인 옵션으로만 실제 랩 API·13개 시나리오를 실행합니다. 정답률 평가는 별도입니다."""

import json
import os
import unittest
from uuid import uuid4

import httpx
from fastapi import FastAPI

from glance_core.rag.lab.api import router
from glance_core.rag.lab.runtime import LabRuntime
from glance_core.rag.lab.scenarios import SCENARIOS


@unittest.skipUnless(os.environ.get("RAG_RUN_LAB_LIVE_TESTS") == "1", "실제 랩 실행은 RAG_RUN_LAB_LIVE_TESTS=1로 선택")
class LiveLabTest(unittest.IsolatedAsyncioTestCase):
    async def test_scenario_flows_through_lab_api(self):
        lab = await LabRuntime.from_env()
        app = FastAPI()
        app.state.rag_lab = lab
        app.include_router(router)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                status = (await client.get("/api/rag-lab/status")).json()
                mode = os.environ.get("RAG_LAB_RETRIEVAL_MODE", "dense")
                self.assertIn(mode, ("dense", "bm25", "hybrid"))
                ready = status["modes"][mode]
                self.assertTrue(ready["ready"], ready["error"])
                preset = "conditional" if status["configured"]["decision"] else "baseline"
                selected = SCENARIOS if os.environ.get("RAG_LAB_ALL_SCENARIOS") == "1" else SCENARIOS[:1]
                for scenario in selected:
                    with self.subTest(scenario=scenario["scenario_id"]):
                        documents = await client.get(f"/api/rag-lab/exhibits/{scenario['id']}/documents")
                        self.assertEqual(documents.status_code, 200)
                        self.assertGreater(documents.json()["total_chunks"], 0)
                        session = (await client.post("/api/rag-lab/sessions", json={"artwork_id": scenario["id"]})).json()
                        sid = session["session_id"]
                        questions = [("intro", "")] + [("question", q["text"]) for q in scenario["questions"]]
                        previous_answer = None
                        try:
                            for kind, question in questions:
                                response = await client.post(f"/api/rag-lab/sessions/{sid}/runs", json={
                                    "run_id": str(uuid4()), "kind": kind, "question": question,
                                    "preset": preset, "retrieval_mode": mode})
                                self.assertEqual(response.status_code, 200)
                                events = [json.loads(line) for line in response.text.splitlines()]
                                self.assertEqual(events[-1]["type"], "run_finished", events[-1])
                                self.assertEqual([e["seq"] for e in events], list(range(len(events))))
                                start = events[0]["data"]
                                self.assertEqual(start["settings"]["retrieval_mode"], mode)
                                if previous_answer is None:
                                    self.assertEqual(start["history"], [])
                                else:
                                    self.assertIn(previous_answer, [m["text"] for m in start["history"]])
                                previous_answer = events[-1]["data"]["answer"]
                                self.assertTrue(previous_answer.strip())
                                if kind == "intro":
                                    cached = next(e["data"] for e in events if e["type"] == "auto_commentary")
                                    self.assertEqual(cached["status"], "hit")
                                    self.assertTrue(next(e["data"]["sources"] for e in events if e["type"] == "sources"))
                                    self.assertFalse(any(e["type"] in ("prompt", "retrieval", "decision") for e in events))
                                    decision_status, retrieval_status = "not_called", "precomputed"
                                else:
                                    prompt = next(e["data"] for e in events if e["type"] == "prompt" and e["data"]["purpose"] == "answer")
                                    actual = json.loads(prompt["input_text"])
                                    self.assertEqual(actual["recent_dialogue"], start["history"])
                                    retrieval = next(e["data"] for e in events if e["type"] == "retrieval")
                                    if retrieval["evidence"]:
                                        room = retrieval["scope"]["room"]
                                        self.assertTrue(all(room in e["rooms"] for e in retrieval["evidence"]))
                                    decision = next(e["data"] for e in events if e["type"] == "decision")
                                    decision_status, retrieval_status = decision["status"], retrieval["status"]
                                print(json.dumps({"scenario": scenario["scenario_id"], "kind": kind,
                                    "question": start["question"], "decision": decision_status,
                                    "retrieval": retrieval_status, "answer": previous_answer}, ensure_ascii=False), flush=True)
                        finally:
                            await client.delete(f"/api/rag-lab/sessions/{sid}")
        finally:
            await lab.aclose()


if __name__ == "__main__":
    unittest.main()
