import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from glance_core.orchestration.artwork_state import ArtworkTracker, tracker_from_env
from glance_core.orchestration.tts_audio import TtsAudioWriter
from glance_core.orchestration.turn_context import DialogueHistory
from glance_core.orchestration.turn_record import TurnRecord, TurnRecorder

if TYPE_CHECKING:
    from glance_core.orchestration.auto_commentary import AutoCommentary

logger = logging.getLogger(__name__)

# 후보 발화 최대 길이: 16kHz 16-bit mono PCM 15초. api.events.MAX_SPEECH_BYTES와 같은 값이다.
MAX_CANDIDATE_BYTES = 16000 * 2 * 15

# 후보 발화 메서드의 거절·오류 코드.
CANDIDATE_MISMATCH = "CANDIDATE_MISMATCH"  # 후보가 없거나 client_utterance_id가 다르다.
CANDIDATE_TOO_LONG = "CANDIDATE_TOO_LONG"  # 누적 byte가 상한을 넘었다.
CANDIDATE_INVALIDATED = "CANDIDATE_INVALIDATED"  # 보류한 턴이 취소됐거나 작품이 바뀌었다.


@dataclass
class TurnMeta:
    """턴을 발급할 때 확보하는 기록용 문맥. 턴이 기록되면 지워진다."""

    trigger: str
    artwork_id: str | None
    context_version: int
    started: float = field(default_factory=monotonic)
    running: bool = False  # _guarded_turn에 들어갔는지. 들어간 뒤의 기록은 그 finally가 맡는다.
    error_code: str | None = None  # 입력 오류 등 원래 오류 코드


@dataclass
class CandidateDraft:
    """candidate_draft로 미리 시작한 STT. byte_length는 그 STT가 쓴 누적 PCM 길이이다."""

    byte_length: int
    task: "asyncio.Task"  # 결과는 candidate_audio.DraftStt. 예외를 밖으로 내지 않는다.
    reused: bool = False  # candidate_end가 이 전사를 썼다.
    discarded: bool = False  # 버려졌다(길이 불일치·실패·무효화).


@dataclass
class Candidate:
    """후보 발화 1개의 추적 상태. 해설 턴을 보류한 채 요청 여부를 판별받는 입력이다."""

    client_utterance_id: str
    held_turn_id: str | None
    context_version: int  # 시작 시점의 작품 문맥. 달라지면 작품이 바뀐 것이다.
    byte_length: int = 0
    started: float = field(default_factory=monotonic)
    error: str | None = None  # 오류 상태 코드. 오류가 나면 이후 byte는 더 받지 않는다.
    pcm: bytearray = field(default_factory=bytearray, repr=False)  # add_candidate_audio로 받은 PCM
    draft: CandidateDraft | None = field(default=None, repr=False)  # 최신 draft. 새 draft가 오면 이전 것을 취소하고 대체한다.
    drafts_started: int = 0  # 이 후보에서 시작한 draft 수(대체된 것 포함)

    def discard_draft(self, reason: str) -> None:
        """미리 시작한 STT가 남아 있으면 취소하고 버린 것으로 센다. 재사용됐거나 이미 버렸으면 아무것도 하지 않는다."""
        draft = self.draft
        if draft is None or draft.reused or draft.discarded:
            return
        draft.discarded = True
        if not draft.task.done():
            draft.task.cancel()
        logger.info("candidate_draft_wasted candidate_id=%s byte_length=%d reason=%s",
                    self.client_utterance_id, draft.byte_length, reason)


@dataclass(frozen=True)
class CandidateResult:
    ok: bool
    code: str | None = None  # ok가 False일 때의 오류 코드
    replaced: bool = False  # start가 이전 후보를 버리고 교체했는지
    replaced_id: str | None = None  # 교체되어 버려진 이전 후보의 client_utterance_id
    candidate: Candidate | None = None  # end가 비운 후보(오류 상태 포함). 판별이 이 후보의 오디오를 쓴다.


_CANDIDATE_OK = CandidateResult(True)


@dataclass
class Session:
    session_id: str
    next_frame_seq: int = 0
    # 현재 턴. 발화 ID(client_utterance_id)는 이 턴이 어느 발화에서 시작됐는지 기억한다.
    turn_id: str | None = None
    utterance_id: str | None = None
    turn_task: asyncio.Task | None = field(default=None, repr=False)
    _event_seq: int = field(default=0, repr=False)
    # 프레임별 Vision 관측으로 확정한 현재 작품.
    artwork: ArtworkTracker = field(default_factory=tracker_from_env, repr=False)
    # RAG에 넘길 최근 대화.
    history: DialogueHistory = field(default_factory=DialogueHistory, repr=False)
    # 자동해설 상태. 해설을 끝까지 들은(playback_end) 작품, 작품별 오류 횟수, 현재 자동해설 턴.
    auto_done: set[str] = field(default_factory=set, repr=False)
    auto_attempts: dict[str, int] = field(default_factory=dict, repr=False)
    auto_turn_id: str | None = None
    auto_turn_artwork_id: str | None = None  # UNKNOWN 고정 안내 턴은 None
    unknown_notified: bool = False  # NO_ARTWORK를 보기 전까지 UNKNOWN 안내는 한 번만
    # turn_end까지 보냈지만 Web의 playback_end·playback_abort를 아직 못 받은 턴(사용자 턴 포함)과,
    # 그 신호를 기다리는 한계 시각(time.monotonic 기준). 없으면 None이다.
    playback_turn_id: str | None = field(default=None, repr=False)
    playback_deadline: float = field(default=0.0, repr=False)
    # WebSocket 연결이 붙인 자동해설 실행기. 연결이 없으면 None이다.
    auto: "AutoCommentary | None" = field(default=None, repr=False)
    # 취소된 턴의 사유(turn_id → reason). 턴 기록이 종료 시 꺼내 간다.
    cancel_reasons: dict[str, str] = field(default_factory=dict, repr=False)
    # 아직 기록되지 않은 턴(turn_id → 기록용 문맥). 종료 처리는 여기서 꺼낸 쪽만 한 번 실행한다.
    open_turns: dict[str, TurnMeta] = field(default_factory=dict, repr=False)
    # 후보 발화. 세션당 최대 1개이고, 없으면 None이다.
    candidate: Candidate | None = field(default=None, repr=False)
    # candidate_end를 받아 판별(STT) 중인 후보. 새 후보·취소·작품 전환이 오면 비워져 늦은 결과가 버려진다.
    pending_decision: Candidate | None = field(default=None, repr=False)
    # 연결이 붙이는 기록기 접근자. task가 시작되기 전에 끝난 턴을 Session이 직접 기록할 때 쓴다.
    get_recorder: Callable[[], TurnRecorder | None] = field(default=lambda: None, repr=False)
    # 연결이 붙이는 TTS 음성 저장 writer. TTS_AUDIO_DIR가 꺼져 있으면 None이다.
    tts_audio: TtsAudioWriter | None = field(default=None, repr=False)

    def next_event_seq(self) -> int:
        """서버 이벤트 seq. 세션 안에서 0부터 하나씩 늘린다."""
        seq, self._event_seq = self._event_seq, self._event_seq + 1
        return seq

    def start_turn(self, utterance_id: str | None = None, trigger: str = "user_speech") -> str:
        """이전 턴이 있으면 취소하고 새 turn_id를 발급한다. task는 set_turn_task로 연결한다."""
        self.cancel_turn("replaced")
        self.turn_id = str(uuid4())
        self.utterance_id = utterance_id
        current = self.artwork.current
        self.open_turns[self.turn_id] = TurnMeta(
            trigger, current.artwork_id if current else None, self.artwork.context_version
        )
        return self.turn_id

    def expect_playback(self, turn_id: str, deadline: float) -> None:
        """turn_end를 보낸 턴의 재생 완료 신호를 deadline(monotonic)까지 기다린다. 현재 턴만 기록한다."""
        if self.is_current(turn_id):
            self.playback_turn_id = turn_id
            self.playback_deadline = deadline

    def clear_playback(self, turn_id: str | None = None) -> bool:
        """재생 대기를 끝낸다. turn_id를 주면 그 턴을 기다리던 경우에만 비운다. 비웠으면 True."""
        if self.playback_turn_id is None or (turn_id is not None and self.playback_turn_id != turn_id):
            return False
        self.playback_turn_id = None
        return True

    def set_turn_task(self, turn_id: str, task: asyncio.Task) -> None:
        """turn_id가 아직 현재 턴일 때만 task를 연결한다. 아니면 task를 바로 취소한다."""
        if self.turn_id == turn_id:
            self.turn_task = task
        else:
            task.cancel()

    def mark_turn_running(self, turn_id: str) -> None:
        """턴 task가 실행을 시작했다. 이후 종료 기록은 task의 finally가 close_turn으로 맡는다."""
        meta = self.open_turns.get(turn_id)
        if meta is not None:
            meta.running = True

    def close_turn(self, turn_id: str) -> tuple[str | None, str | None] | None:
        """턴의 종료 처리권을 가져온다. (취소 사유, 오류 코드)를 주며, 이미 처리된 턴이면 None이다."""
        meta = self.open_turns.pop(turn_id, None)
        reason = self.cancel_reasons.pop(turn_id, None)
        return None if meta is None else (reason, meta.error_code)

    def _record_unstarted(self, turn_id: str, meta: TurnMeta, reason: str) -> None:
        """task가 시작되지 않은 채 끝난 턴(speech_end 전 종료, 실행 전 취소 등)을 직접 기록한다."""
        self.close_turn(turn_id)
        recorder = self.get_recorder()
        if recorder is None:
            return
        try:
            recorder.record(
                TurnRecord(
                    session_id=self.session_id,
                    turn_id=turn_id,
                    trigger=meta.trigger,
                    status="error" if meta.error_code else "cancelled",
                    artwork_id=meta.artwork_id,
                    context_version=meta.context_version,
                    reason=meta.error_code or reason,
                    timings={"server_elapsed_ms": round((monotonic() - meta.started) * 1000, 1)},
                )
            )
        except Exception as error:
            logger.warning("turn record failed: turn_id=%s error=%s", turn_id, type(error).__name__)

    def cancel_turn(self, reason: str = "unspecified", *, error_code: str | None = None) -> None:
        """진행 중인 턴 task를 취소하고 턴 상태를 비운다. reason은 턴 기록에 남는다.

        error_code가 있으면 단순 취소가 아니라 그 오류 코드로 끝난 턴으로 기록한다.
        task가 시작되기 전(speech_end 전, 실행 전 취소)에 끝나면 여기서 직접 기록한다.
        """
        turn_id = self.turn_id
        if turn_id is not None:
            self.clear_playback(turn_id)  # 취소·교체된 턴의 재생은 더 기다리지 않는다.
        if turn_id is not None and self.candidate and self.candidate.held_turn_id == turn_id:
            self.candidate.discard_draft("held_turn_cancelled")
            self.candidate = None  # 보류한 턴이 취소됐다. 해설을 재개하지 않는다.
        meta = self.open_turns.get(turn_id) if turn_id is not None else None
        if meta is not None:
            meta.error_code = error_code or meta.error_code
            if meta.running:
                self.cancel_reasons[turn_id] = reason  # task의 finally가 꺼내 간다.
            else:
                self._record_unstarted(turn_id, meta, reason)
        task, self.turn_task = self.turn_task, None
        self.turn_id = self.utterance_id = None
        # 턴 task가 스스로 재시도 턴을 시작할 때 자기 자신을 취소하지 않는다.
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _candidate_for(self, client_utterance_id: str) -> Candidate | CandidateResult:
        """id가 맞는 후보를 준다. 작품이 바뀌었으면 후보를 무효화하고 오류 결과를 준다."""
        candidate = self.candidate
        if candidate is None or candidate.client_utterance_id != client_utterance_id:
            return CandidateResult(False, CANDIDATE_MISMATCH)
        if self.invalidate_stale_candidate():
            return CandidateResult(False, CANDIDATE_INVALIDATED)
        return candidate

    def invalidate_stale_candidate(self) -> bool:
        """작품이 바뀐(context_version 변경) 후보를 비운다. 비웠으면 True. 작품 전환 시 호출한다."""
        stale = False
        candidate = self.candidate
        if candidate is not None and candidate.context_version != self.artwork.context_version:
            candidate.discard_draft("artwork_changed")
            self.candidate = None
            stale = True
        pending = self.pending_decision
        if pending is not None and pending.context_version != self.artwork.context_version:
            pending.discard_draft("artwork_changed")
            self.pending_decision = None
            stale = True
        return stale

    def start_candidate(self, client_utterance_id: str, held_turn_id: str | None = None) -> CandidateResult:
        """후보를 시작한다. 이미 유효한 후보가 있으면 버리고 새 후보로 교체한다(최신 후보만 유효).

        교체되면 결과의 replaced=True, replaced_id에 이전 후보 id를 담는다.
        이전 id로 오는 add/end/cancel은 CANDIDATE_MISMATCH를 받는다.
        """
        self.invalidate_stale_candidate()
        previous = self.candidate
        if previous is not None:
            previous.discard_draft("replaced")
        if self.pending_decision is not None:
            self.pending_decision.discard_draft("replaced")
        self.pending_decision = None  # 새 후보가 시작되면 판별 중이던 이전 후보의 결과는 버린다.
        self.candidate = Candidate(client_utterance_id, held_turn_id, self.artwork.context_version)
        if previous is None:
            return _CANDIDATE_OK
        return CandidateResult(True, replaced=True, replaced_id=previous.client_utterance_id)

    def add_candidate_bytes(self, client_utterance_id: str, size: int) -> CandidateResult:
        """후보에 오디오 byte를 누적한다. 상한을 넘으면 후보를 오류 상태로 표시한다."""
        found = self._candidate_for(client_utterance_id)
        if isinstance(found, CandidateResult):
            return found
        if found.error is None:
            found.byte_length += size
            if found.byte_length > MAX_CANDIDATE_BYTES:
                found.error = CANDIDATE_TOO_LONG
        return _CANDIDATE_OK if found.error is None else CandidateResult(False, found.error)

    def add_candidate_audio(self, client_utterance_id: str, data: bytes) -> CandidateResult:
        """후보에 PCM을 누적한다. 상한 처리는 add_candidate_bytes와 같고, 오류 뒤에는 오디오를 더 보관하지 않는다."""
        result = self.add_candidate_bytes(client_utterance_id, len(data))
        if result.ok and self.candidate is not None:
            self.candidate.pcm.extend(data)
        return result

    def end_candidate(self, client_utterance_id: str) -> CandidateResult:
        """후보 입력을 마친다. 결과와 관계없이 후보 상태는 비우고, 결과에 그 후보를 담는다.

        오류 상태였다면 그 코드를 준다. 정상이면 후보가 판별 중(pending_decision)이 된다.
        """
        found = self._candidate_for(client_utterance_id)
        if isinstance(found, CandidateResult):
            return found
        self.candidate = None
        if found.error is not None:
            found.discard_draft("candidate_error")
            found.pcm = bytearray()
            return CandidateResult(False, found.error, candidate=found)
        self.pending_decision = found
        return CandidateResult(True, candidate=found)

    def cancel_candidate(self, client_utterance_id: str) -> CandidateResult:
        """클라이언트가 후보를 취소했다. 상태를 비운다. 이미 무효화된 후보면 MISMATCH를 준다."""
        pending = self.pending_decision
        if pending is not None and pending.client_utterance_id == client_utterance_id:
            pending.discard_draft("cancelled")
            self.pending_decision = None  # 판별 중인 후보의 취소. 결과가 늦게 와도 버려진다.
            return _CANDIDATE_OK
        candidate = self.candidate
        if candidate is None or candidate.client_utterance_id != client_utterance_id:
            return CandidateResult(False, CANDIDATE_MISMATCH)
        candidate.discard_draft("cancelled")
        self.candidate = None
        return _CANDIDATE_OK

    def clear_candidates(self, reason: str) -> None:
        """연결 종료 등으로 후보와 판별 중인 후보를 모두 버린다(미리 시작한 STT 포함)."""
        for candidate in (self.candidate, self.pending_decision):
            if candidate is not None:
                candidate.discard_draft(reason)
        self.candidate = self.pending_decision = None

    @property
    def turn_running(self) -> bool:
        """턴 task가 아직 끝나지 않았는지. 끝난 턴의 turn_id는 다음 start_turn까지 남는다."""
        return self.turn_task is not None and not self.turn_task.done()

    @property
    def turn_active(self) -> bool:
        """발급됐고 아직 끝나지 않은 턴이 있는지. task 연결 전(speech_end 전)의 턴도 포함한다."""
        return self.turn_id is not None and (self.turn_task is None or not self.turn_task.done())

    def is_current(self, turn_id: str) -> bool:
        """취소·교체된 턴의 늦은 결과를 버릴 때 확인한다."""
        return self.turn_id is not None and self.turn_id == turn_id


class SessionStore:
    """Scaffold: one Core worker, sessions last for the WebSocket connection."""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        session = Session(session_id=str(uuid4()))
        self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def active(self) -> list[Session]:
        return list(self._sessions.values())

    def remove(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
