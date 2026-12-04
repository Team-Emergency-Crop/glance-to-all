"""RAG 실험용 HTTP API. 기존 /ws/session의 이벤트 계약과 독립적입니다."""

import json
import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from anyio import CancelScope

from .runtime import LabError, LabRuntime
from .scenarios import SCENARIOS

router = APIRouter(prefix="/api/rag-lab", tags=["RAG lab"])


class LabStreamResponse(StreamingResponse):
    """응답 시작/전송 실패나 연결 종료에도 실행 task를 반드시 정리합니다."""

    def __init__(self, content, lab, current):
        super().__init__(content, media_type="application/x-ndjson",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.lab, self.current = lab, current

    async def __call__(self, scope, receive, send):
        try:
            async with asyncio.timeout(self.lab.limits.run_timeout + 5):
                await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await self.lab.finish(self.current)
                await self.body_iterator.aclose()


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artwork_id: str = Field(min_length=1, max_length=128)


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    kind: Literal["intro", "question"]
    question: str = Field(default="", max_length=2000)
    preset: Literal["baseline", "conditional", "always_rewrite"] = "conditional"
    rewrite_service_tier: Literal["default", "fast"] | None = None
    generation_service_tier: Literal["default", "fast"] | None = None
    retrieval_mode: Literal["dense", "bm25", "hybrid"] = "dense"
    search_scope: Literal["room", "corpus"] | None = None
    rerank_enabled: bool = Field(default=False, strict=True)
    pin_artwork_description: bool = Field(default=False, strict=True)
    include_display_summary: bool = Field(default=False, strict=True)
    unconfirmed_artwork: bool = Field(default=False, strict=True)
    prompt_mode: Literal["zero_shot", "few_shot"] = "zero_shot"
    final_k: int | None = Field(default=None, ge=1, strict=True)


class CancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID


class PrewarmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt_mode: Literal["zero_shot", "few_shot"]
    generation_service_tier: Literal["default", "fast"] | None = None


def runtime(request: Request) -> LabRuntime:
    value = getattr(request.app.state, "rag_lab", None)
    if value is None:
        raise HTTPException(503, "RAG 실험실이 준비되지 않았습니다.")
    return value


def http_error(error: LabError) -> HTTPException:
    return HTTPException(error.status_code, str(error))


@router.get("/status")
async def status(request: Request):
    return await runtime(request).status()


@router.get("/exhibits")
async def exhibits():
    return {"exhibits": SCENARIOS}


@router.post("/prewarm")
async def prewarm(body: PrewarmInput, request: Request):
    try:
        return await runtime(request).prewarm(body.prompt_mode, body.generation_service_tier)
    except LabError as error:
        raise http_error(error) from error


@router.get("/exhibits/{artwork_id}/documents")
async def documents(artwork_id: str, request: Request):
    try:
        return await runtime(request).documents(artwork_id)
    except LabError as error:
        raise http_error(error) from error


@router.post("/sessions", status_code=201)
async def create_session(body: SessionInput, request: Request):
    try:
        return runtime(request).create_session(body.artwork_id)
    except LabError as error:
        raise http_error(error) from error


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: UUID, request: Request):
    await runtime(request).delete_session(str(session_id))
    return Response(status_code=204)


@router.post("/sessions/{session_id}/cancel")
async def cancel(session_id: UUID, body: CancelInput, request: Request):
    try:
        return await runtime(request).cancel(str(session_id), str(body.run_id))
    except LabError as error:
        raise http_error(error) from error


@router.post("/sessions/{session_id}/runs")
async def run(session_id: UUID, body: RunInput, request: Request):
    lab = runtime(request)
    try:
        current = lab.start_run(
            str(session_id),
            run_id=str(body.run_id),
            kind=body.kind,
            question=body.question,
            preset=body.preset,
            rewrite_service_tier=body.rewrite_service_tier,
            generation_service_tier=body.generation_service_tier,
            retrieval_mode=body.retrieval_mode,
            search_scope=body.search_scope,
            rerank_enabled=body.rerank_enabled,
            prompt_mode=body.prompt_mode,
            final_k=body.final_k,
            pin_artwork_description=body.pin_artwork_description,
            include_display_summary=body.include_display_summary,
            unconfirmed_artwork=body.unconfirmed_artwork
        )
    except LabError as error:
        raise http_error(error) from error

    async def stream() -> AsyncIterator[str]:
        async with aclosing(lab.events(current)) as events:
            async for event in events:
                yield json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n"

    return LabStreamResponse(stream(), lab, current)
