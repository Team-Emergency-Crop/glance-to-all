"""개발용 가짜 Vision. 실제 Vision 모델이 없을 때 작품 확정·RAG 맥락을 E2E로 확인하려고 쓴다."""

from glance.v1 import common_pb2, vision_pb2

FAKE_ARTWORK_ID = "fake-artwork-1"
FAKE_ARTWORK_TITLE = "가짜 작품(개발용)"


class FakeVision:
    """VisionClient와 같은 인터페이스. 항상 같은 작품을 RECOGNIZED로 돌려준다."""

    async def transport_status(self) -> str:
        return "SERVING"

    async def recognize(self, session_id: str, request_id: str, frame_seq: int, image: bytes):
        return vision_pb2.RecognizeFrameResponse(
            metadata=common_pb2.RequestMetadata(session_id=session_id, request_id=request_id),
            frame_seq=frame_seq,
            outcome=vision_pb2.RECOGNITION_OUTCOME_RECOGNIZED,
            selected_artwork=common_pb2.ArtworkRef(
                artwork_id=FAKE_ARTWORK_ID, title=FAKE_ARTWORK_TITLE
            ),
        )

    async def close(self) -> None:
        pass
