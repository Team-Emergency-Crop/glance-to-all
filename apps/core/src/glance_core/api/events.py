from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PingEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["ping"]
    request_id: str = Field(min_length=1, max_length=128)
