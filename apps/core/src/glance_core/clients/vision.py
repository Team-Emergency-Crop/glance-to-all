import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc

from glance.v1 import common_pb2, vision_pb2, vision_pb2_grpc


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

    async def recognize(self, session_id: str, request_id: str, frame_seq: int, image: bytes):
        request = vision_pb2.RecognizeFrameRequest(
            metadata=common_pb2.RequestMetadata(session_id=session_id, request_id=request_id),
            frame_seq=frame_seq,
            image=image,
            mime_type="image/jpeg",
        )
        return await self.stub.RecognizeFrame(request, timeout=self.timeout)

    async def close(self) -> None:
        await self.channel.close()
