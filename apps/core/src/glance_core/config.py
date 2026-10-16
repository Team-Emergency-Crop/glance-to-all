import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    vision_address: str = os.getenv("VISION_ADDRESS", "127.0.0.1:50051")
    vision_timeout: float = float(os.getenv("VISION_TIMEOUT_SECONDS", "2"))
