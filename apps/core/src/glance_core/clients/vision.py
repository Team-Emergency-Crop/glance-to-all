from dataclasses import dataclass, field

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc

from glance.v1 import common_pb2, vision_pb2, vision_pb2_grpc

# Vision이 trailing metadata로 보내는 단계별 처리 시간. apps/vision의 pipeline.TIMING_METADATA_KEY와 같다.
TIMING_METADATA_KEY = "vision-timing"
TIMING_STAGES = ("decode", "detect", "embed", "decide", "total")
# Vision이 trailing metadata로 보내는 S3 대상 박스(화면 비율 x1,y1,x2,y2,conf). pipeline.TARGET_METADATA_KEY와 같다.
TARGET_METADATA_KEY = "vision-target"


@dataclass(frozen=True)
class VisionReply:
    response: vision_pb2.RecognizeFrameResponse
    # 단계별 ms. 개발용 측정값이라 비어 있을 수 있으며 응답 본문 계약에는 포함하지 않는다.
    timings: dict[str, float] = field(default_factory=dict)
    # S3 대상 박스(화면 비율 x1, y1, x2, y2, conf). 시연 화면 표시용이며 없을 수 있다.
    target_box: tuple[float, float, float, float, float] | None = None


def parse_timings(text: str) -> dict[str, float]:
    """`decode=2.1;detect=38.0;...` → dict. 형식이 어긋난 항목은 건너뛴다."""
    timings: dict[str, float] = {}
    for item in text.split(";"):
        stage, _, value = item.partition("=")
        try:
            number = float(value)
        except ValueError:
            continue
        if stage in TIMING_STAGES and number >= 0:
            timings[stage] = number
    return timings


def parse_target(text: str) -> tuple[float, float, float, float, float] | None:
    """`0.1250,0.2000,0.6000,0.9000,0.912` → 박스. 범위·순서가 어긋나면 None(표시용이라 실패시키지 않는다)."""
    try:
        values = tuple(float(item) for item in text.split(","))
    except ValueError:
        return None
    if len(values) != 5 or not all(0.0 <= value <= 1.0 for value in values):
        return None
    x1, y1, x2, y2, _ = values
    return values if x2 > x1 and y2 > y1 else None


def target_from_metadata(metadata) -> tuple[float, float, float, float, float] | None:
    for key, value in metadata or ():
        if key == TARGET_METADATA_KEY and isinstance(value, str):
            return parse_target(value)
    return None


def timings_from_metadata(metadata) -> dict[str, float]:
    for key, value in metadata or ():
        if key == TIMING_METADATA_KEY and isinstance(value, str):
            return parse_timings(value)
    return {}


class VisionClient:
    def __init__(self, address: str, timeout: float) -> None:
        self.channel = grpc.aio.insecure_channel(address)
        self.stub = vision_pb2_grpc.VisionServiceStub(self.channel)
        self.health = health_pb2_grpc.HealthStub(self.channel)
        self.timeout = timeout

    async def transport_status(self) -> str:
        response = await self.health.Check(
            health_pb2.HealthCheckRequest(service=""), timeout=self.timeout
        )
        return health_pb2.HealthCheckResponse.ServingStatus.Name(response.status)

    async def recognize(self, session_id: str, request_id: str, frame_seq: int, image: bytes) -> VisionReply:
        request = vision_pb2.RecognizeFrameRequest(
            metadata=common_pb2.RequestMetadata(session_id=session_id, request_id=request_id),
            frame_seq=frame_seq,
            image=image,
            mime_type="image/jpeg",
        )
        call = self.stub.RecognizeFrame(request, timeout=self.timeout)
        response = await call
        metadata = await call.trailing_metadata()
        return VisionReply(response, timings_from_metadata(metadata), target_from_metadata(metadata))

    async def close(self) -> None:
        await self.channel.close()
