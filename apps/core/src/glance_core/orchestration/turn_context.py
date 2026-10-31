"""턴 문맥(TurnContext) 생성.

proto 주석: Orchestrator가 생성하는 작업 시작 시점의 불변 문맥 사본.
Worker는 세션 상태를 수정하지 않는다. RPC마다 ref.metadata.request_id는 다르다.
"""

from __future__ import annotations

import uuid
from collections import deque

from glance.v1 import common_pb2


class DialogueHistory:
    """최근 대화를 최대 max_messages개까지만 보관한다. 오래된 것부터 버린다."""

    def __init__(self, max_messages: int = 8) -> None:
        self._messages: deque[tuple[int, str]] = deque(maxlen=max_messages)

    def add_user(self, text: str) -> None:
        self._add(common_pb2.DIALOGUE_ROLE_USER, text)

    def add_assistant(self, text: str) -> None:
        self._add(common_pb2.DIALOGUE_ROLE_ASSISTANT, text)

    def _add(self, role: int, text: str) -> None:
        if text:
            self._messages.append((role, text))

    def snapshot(self) -> list[common_pb2.DialogueMessage]:
        """호출 시점의 새 사본. 이후 변경에 영향받지 않는다."""
        return [common_pb2.DialogueMessage(role=role, text=text) for role, text in self._messages]


def build_turn_context(
    session_id: str,
    turn_id: str,
    artwork: common_pb2.ArtworkRef | None,
    context_version: int,
    history: DialogueHistory,
    language: str = "ko-KR",
) -> common_pb2.TurnContext:
    context = common_pb2.TurnContext(
        ref=common_pb2.TurnRef(
            metadata=common_pb2.RequestMetadata(
                session_id=session_id,
                request_id=str(uuid.uuid4()),
            ),
            turn_id=turn_id,
            artwork_context_version=context_version,
        ),
        language=language,
        recent_dialogue=history.snapshot(),
    )
    if artwork is not None:
        context.artwork.CopyFrom(artwork)
    return context
