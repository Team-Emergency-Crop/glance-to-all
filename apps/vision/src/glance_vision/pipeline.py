class VisionPipeline:
    """Implement detection -> crop -> ArtworkIdentifier without changing Core."""

    async def recognize(self, image: bytes):
        raise NotImplementedError("Vision 검출·작품 판별 모델이 아직 연결되지 않았습니다.")
