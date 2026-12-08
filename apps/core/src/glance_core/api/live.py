import time

from fastapi import APIRouter, HTTPException, Response

from glance_core.orchestration.live_state import live_store

router = APIRouter()


@router.get("/api/live/latest")
async def latest() -> dict:
    from glance_core.api.docent import ARTWORKS  # 순환 import를 피하려고 함수 안에서 가져온다.

    turn = live_store.turns[-1] if live_store.turns else None
    if turn is None:
        return {"session_id": live_store.session_id, "now": time.time(), "turn": None}
    art = next((a for a in ARTWORKS if a.id == turn.artwork_id), None)
    return {
        "session_id": live_store.session_id,
        "now": time.time(),
        "turn": {
            "turn_id": turn.turn_id,
            "trigger": turn.trigger,
            "done": turn.done,
            "updated_at": turn.updated_at,
            "artwork": {"id": art.id, "title": art.title, "image": f"/docent-artworks/{art.id}.webp"} if art else None,
            "text": " ".join(turn.phrases),
            "chunks": len(turn.audio),
            "timings": turn.timings,
            "status": turn.status,
        },
    }


@router.get("/api/live/audio/{turn_id}/{seq}")
async def audio(turn_id: str, seq: int) -> Response:
    data = live_store.get_audio(turn_id, seq)
    if data is None:
        raise HTTPException(status_code=404)
    return Response(data, media_type="audio/wav", headers={"Cache-Control": "no-store"})
