import asyncio
import logging
import os

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from glance.v1 import vision_pb2_grpc
from glance_vision.pipeline import VisionPipeline


class VisionService(vision_pb2_grpc.VisionServiceServicer):
    def __init__(self) -> None:
        self.pipeline = VisionPipeline()

    async def RecognizeFrame(self, request, context):
        if not request.metadata.session_id or not request.metadata.request_id:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "session_id/request_id가 필요합니다.")
        if request.mime_type != "image/jpeg" or not request.image:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "비어 있지 않은 JPEG가 필요합니다.")
        try:
            return await self.pipeline.recognize(request.image)
        except NotImplementedError as error:
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, str(error))


async def serve() -> None:
    server = grpc.aio.server(options=[("grpc.max_receive_message_length", 5 * 1024 * 1024)])
    vision_pb2_grpc.add_VisionServiceServicer_to_server(VisionService(), server)
    health_service = health.aio.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_service, server)
    # Empty service reports transport liveness. Business readiness remains NOT_SERVING.
    await health_service.set("", health_pb2.HealthCheckResponse.SERVING)
    await health_service.set("glance.v1.VisionService", health_pb2.HealthCheckResponse.NOT_SERVING)
    address = f"{os.getenv('VISION_HOST', '127.0.0.1')}:{os.getenv('VISION_PORT', '50051')}"
    if server.add_insecure_port(address) == 0:
        raise RuntimeError(f"Vision 포트를 열 수 없습니다: {address}")
    await server.start()
    logging.info("Vision gRPC scaffold listening on %s (recognition not implemented)", address)
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(grace=2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
