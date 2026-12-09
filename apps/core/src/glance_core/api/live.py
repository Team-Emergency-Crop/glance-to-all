import time

from fastapi import APIRouter, HTTPException, Response

from glance_core.orchestration.live_state import live_store

router = APIRouter()


def _frame() -> dict | None:
    """마지막 인식 프레임 정보. 사진은 version이 바뀔 때만 /api/live/frame/{version}으로 받는다."""
    frame = live_store.frame
    if frame is None:
        return None
    box = None
    if frame.box is not None:
        x1, y1, x2, y2, conf = frame.box
        box = {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "conf": conf}
    return {
        "version": frame.version,
        "session_id": frame.session_id,
        "frame_seq": frame.frame_seq,
        "artwork_id": frame.artwork_id,
        "title": frame.title,
        "box": box,
        "at": frame.at,
        "image": f"/api/live/frame/{frame.version}",
    }


@router.get("/api/live/latest")
async def latest() -> dict:
    from glance_core.api.docent import ARTWORKS  # 순환 import를 피하려고 함수 안에서 가져온다.

    turn = live_store.turns[-1] if live_store.turns else None
    if turn is None:
        return {"session_id": live_store.session_id, "now": time.time(), "turn": None, "frame": _frame()}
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
        "frame": _frame(),
    }


@router.get("/api/live/frame/{version}")
async def frame_image(version: int) -> Response:
    frame = live_store.frame
    if frame is None or frame.version != version:
        raise HTTPException(status_code=404)
    # 주변 관람객이 찍힐 수 있으므로 캐시하지 않는다.
    return Response(frame.image, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/api/live/audio/{turn_id}/{seq}")
async def audio(turn_id: str, seq: int) -> Response:
    data = live_store.get_audio(turn_id, seq)
    if data is None:
        raise HTTPException(status_code=404)
    return Response(data, media_type="audio/wav", headers={"Cache-Control": "no-store"})
