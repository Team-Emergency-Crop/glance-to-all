import asyncio
import logging
import os

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from glance.v1 import vision_pb2_grpc
from glance_vision.pipeline import TARGET_METADATA_KEY, TIMING_METADATA_KEY, VisionPipeline, format_target, format_timings


class VisionService(vision_pb2_grpc.VisionServiceServicer):
    def __init__(self, pipeline: VisionPipeline) -> None:
        self.pipeline = pipeline

    async def RecognizeFrame(self, request, context):
        if not request.metadata.session_id or not request.metadata.request_id:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "session_id/request_id가 필요합니다.")
        if request.mime_type != "image/jpeg" or not request.image:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "비어 있지 않은 JPEG가 필요합니다.")
        if not self.pipeline.ready:
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "Vision 모델을 불러오지 못해 인식할 수 없습니다.")
        try:
            # 추론(약 0.2초)은 CPU 작업이라 이벤트 루프를 막지 않도록 스레드에서 돌린다.
            response, timings, box = await asyncio.to_thread(self.pipeline.recognize_with_details, request)
        except ValueError as error:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(error))
        # 단계별 처리 시간과 S3 대상 박스는 개발·시연용 값이라 응답 본문(proto)이 아닌 trailing metadata로 보낸다.
        metadata = [(TIMING_METADATA_KEY, format_timings(timings))]
        target = format_target(box)
        if target is not None:
            metadata.append((TARGET_METADATA_KEY, target))
        context.set_trailing_metadata(tuple(metadata))
        return response


def load_pipeline() -> VisionPipeline:
    """모델이 없으면 인식 없이 뜬다(CI·모델 미배포 환경). 서비스 health는 NOT_SERVING으로 둔다."""
    pipeline = VisionPipeline()
    try:
        pipeline.load()
        logging.info("Vision models loaded: %s", pipeline.model_version)
    except (FileNotFoundError, ValueError) as error:
        logging.warning("Vision models not loaded, recognition disabled: %s", error)
    return pipeline


async def serve() -> None:
    server = grpc.aio.server(options=[("grpc.max_receive_message_length", 5 * 1024 * 1024)])
    pipeline = load_pipeline()
    vision_pb2_grpc.add_VisionServiceServicer_to_server(VisionService(pipeline), server)
    health_service = health.aio.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_service, server)
    # 빈 서비스 이름은 transport 생존, VisionService는 모델을 불러왔을 때만 SERVING이다.
    await health_service.set("", health_pb2.HealthCheckResponse.SERVING)
    await health_service.set("glance.v1.VisionService", health_pb2.HealthCheckResponse.SERVING if pipeline.ready
                             else health_pb2.HealthCheckResponse.NOT_SERVING)
    address = f"{os.getenv('VISION_HOST', '127.0.0.1')}:{os.getenv('VISION_PORT', '50051')}"
    if server.add_insecure_port(address) == 0:
        raise RuntimeError(f"Vision 포트를 열 수 없습니다: {address}")
    await server.start()
    logging.info("Vision gRPC listening on %s (recognition %s)", address, "ready" if pipeline.ready else "disabled")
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
