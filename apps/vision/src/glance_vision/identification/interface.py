from typing import Protocol

from glance.v1.vision_pb2 import RecognizeFrameResponse


class ArtworkIdentifier(Protocol):
    """Backend strategy: commercial multimodal API OR local model/search."""

    async def identify(self, cropped_image: bytes) -> RecognizeFrameResponse: ...
