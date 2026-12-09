# AIUI Core 답변 재생

공용 Core 연결에서 전달한 WAV를 검사하고, 기본 AudioContext의 실제 샘플레이트로 변환해 이어 재생한다. 새 패키지 의존성은 없다. 기존 Web의 `core-socket.ts` 프레임 검사, `receiver.ts` 턴·완료 정책, `queue.ts` 용량·예약 정책을 AIUI용 순수 JS로 이식했다.

팀원 Probe 4.1에서는 24kHz AudioContext 생성이 실패했고 기본 44.1kHz Context와 리샘플 재생이 동작했다. 그래서 기본 생성자는 `new AudioContext()`이며 출력 레이트를 고정하지 않는다. 이번 구현 자체의 안경 실행은 미검증이다.

## 구현 범위

- `audio-frame.js`: Core binary 헤더 길이·JSON·식별자·메타데이터와 RIFF 청크를 검사한다. PCM16LE mono, 레이트·샘플 수·길이를 대조하며 44바이트 고정 WAV 헤더를 가정하지 않는다. 받은 버퍼가 재사용돼도 안전하게 PCM을 복사한다.
- `resamplePcm16`: PCM을 little-endian으로 읽어 Float32로 변환하며 기기 레이트로 선형 보간한다. 출력 길이는 가장 가까운 샘플 수로 맞춘다.
- `core-audio-output.js`: 현재 세션·턴·문맥에 맞는 연속 청크만 수용한다. 최대 3개를 앞서 예약하고 첫 재생·버퍼 부족 뒤에만 30ms 여유를 둔다. 보류·출력 차단 중 데이터도 용량에 포함한다.
- 마지막 정상 onended와 turn_end 개수가 모두 맞을 때만 playback_end를 한 번 보낸다. 0청크 턴은 정상 EOF에서 완료하며 보류 중이면 복귀를 기다린다. 취소 뒤 onended는 무시한다.
- 사용자의 명시적 중단은 playback_abort(stopped), 수신·재생 실패는 playback_abort(error)다. 질문 시작·Core 취소·문맥 변경·연결 종료에는 중복 abort를 보내지 않는다.

Core wire 계약과 Web 앱은 변경하지 않았다. 소켓 연결, JSON 봉투의 session/seq 검사, 사용자 발화 ID 대조와 자동 해설 수용 판단은 [세션 모듈](../core-session-js/README.md)이 맡는다. 재연결 정책은 앱이 정한다. **검증하지 않은 turn_start를 activate에 바로 넘기면 늦은 턴이 재생될 수 있다.**

## 통합 앱에서 연결

아래 접점은 통합 앱이 제공할 인터페이스다. 기존 Web `CoreAudioSocket`의 private socket을 직접 꺼내 쓰는 예시는 아니다. 공용 연결 하나를 기준으로, 연결마다 출력 인스턴스를 만들고 연결 교체 시 이전 인스턴스를 dispose한다.

```js
import { createCoreAudioOutput } from './audio-output-js/core-audio-output.js';
import { createButtonSpeechInput } from './audio-input-js/button-speech-input.js';
import wx from 'wx';

const connection = getCoreConnection(); // 검증된 session.created 이후 {socket, sessionId}
const output = createCoreAudioOutput({
  sendEvent(event, ref) {
    const current = getCoreConnection();
    if (!current || current.socket !== connection.socket
      || current.sessionId !== ref.sessionId || connection.socket.readyState !== 1) {
      throw new Error('Core connection changed');
    }
    // AIUI WebSocket의 bufferedAmount 제공 여부는 미확인. 값이 있을 때만 적체를 검사한다.
    const pending = connection.socket.bufferedAmount;
    if (typeof pending === 'number' && !(pending >= 0 && pending <= 64 * 1024)) {
      throw new Error('Core send queue is full or invalid');
    }
    return connection.socket.send(JSON.stringify(event));
  },
  onChange: state => renderOutputState(state),
});
output.connect(connection.sessionId);
// 관람 시작/출력 준비 사용자 동작에서 호출. false이면 상태를 표시하고 재시도 제공.
await output.prepare();

const input = createButtonSpeechInput({
  recorder: wx.media.getRecorderManager(),
  getConnection: getCoreConnection,
  createUtteranceId: createUuid,
  stopPlayback(id) {
    output.stop();
    markCurrentUtterance(id); // 이후 이전 질문 응답을 거부하도록 통합 수신 상태도 갱신
  },
  onChange: state => renderInputState(state),
});
```

`markCurrentUtterance`는 최신 질문 ID/상태를 기록하는 앱 접점이다. 입력의 submitted/discarded, Core 오류/turn_end에서 대기 상태도 갱신해야 한다. 자동 해설이 녹음·질문 응답 대기를 덮어쓰지 않도록 기존 `CoreAudioSocket`의 turn_start 분기를 참고한다. 이 문서의 함수들은 연결 예시이며 실행 가능한 AIUI 앱은 아니다.

공용 연결의 **기존 수신 분기**에서 다음을 호출한다. 별도 WebSocket이나 두 번째 onmessage를 만들지 않는다.

| 통합부에서 검증한 사건 | 호출 |
| --- | --- |
| 수용할 turn_start 확정 | `output.activate(ref)` |
| binary ArrayBuffer | `output.receive(frame)` |
| 현재 턴의 turn_end | `output.finish(ref, payload.total_chunks)` |
| 현재 턴의 turn_cancel 또는 Core 턴 오류 | `output.cancel(ref)` |
| 더 최신 작품 문맥 확정 | `output.setContext(version)` |
| 명시적 재생 중단 | `output.stopByUser()` |
| 질문 시작 | 위 input.stopPlayback에서 `output.stop()` |
| 보류/복귀 | `await output.pause()` / `await output.resume()` |
| 연결 상실 | `input.disconnect(); output.disconnect()` |
| 페이지 종료·연결 교체 | `input.dispose(); await output.dispose()` |

ref는 `{sessionId, turnId, artworkContextVersion}`이다. 이는 로컬 수신 상태의 사본으로 Core wire에 추가하지 않는다. 현재 Core wire에는 문맥 버전이 없어 Web은 0을 사용한다. 통합부가 문맥 버전을 관리하면 activate/finish/cancel에 동일한 값을 전달한다. Core 취소를 이미 받은 턴의 늦은 EOF·음성은 적용하지 않는다.

sendEvent는 동기 함수여야 하며 원래 연결에 송신하거나 false/예외로 실패를 알려야 한다. Promise를 반환하는 전송 API는 별도 연결 계층에서 처리해야 한다. 송신 실패는 snapshot.notificationError로 드러내며 같은 세션의 새 턴을 막는다. 통합부는 연결을 정리·재연결한다. 완료 이벤트를 새 세션으로 재전송하지 않는다.

## 상태·용량·정리

`snapshot()`은 `state`(idle/receiving/draining/completed/cancelled/error/disposed), `playbackState`(idle/ready/paused/blocked), ref, 받은/완료 개수, totalChunks, heldBytes, pendingCount, scheduledCount, underrunCount, error, notificationError, caption을 반환한다. `caption`은 지금 재생 중인(아직 끝나지 않은 첫 예약) 청크의 헤더 `text`이며, 없거나 일시정지·턴 종료면 `null`이다. ready는 AudioContext의 실행 상태이며 스피커에서 소리가 나는 순간을 뜻하지 않는다. completed는 로컬 정상 재생 완료이고 Core 접수 ACK는 아니다.

`prepare/resume`가 차단되면 받은 PCM을 유지한다. 화면에서 재생 재시도를 제공하며 재시도에 STT/TTS를 다시 호출하지 않는다. pause는 전용 출력 Context를 suspend하므로 마이크용 Context와 공유하지 않는다. dispose는 source를 정리하고 Context를 닫는다. 현재 턴을 바꾸기 전에 예약 source를 모두 무효화하므로 늦은 ended가 다음 턴을 완료하지 않는다.

JSON 헤더 최대 4KiB, WAV 한 조각 최대 10MiB, 보류 항목 최대 256개, 출력 버퍼 예산 32MiB다. 예산에는 예약된 Float32와 대기 PCM을 포함하고 변환 중 임시 Float32·AudioBuffer도 사전 검사한다. JS 엔진·오디오 장치 자체 오버헤드와 수신 중인 원본 프레임은 별도다. 초과 시 해당 턴 전체를 실패 처리한다.

## 검증과 남은 실기기 확인

저장소의 Node 버전으로 실행한다. 테스트 fixture는 기존 Web의 WAV 인코더를 재사용한다.

```sh
node --test modules/audio-input-js/tests/*.test.js modules/audio-output-js/tests/*.test.js
```

가짜 AudioContext로 순서·완료·보류·취소·오류·용량·세션 교체를 검사하고 입력 모듈과의 끼어들기도 실행한다. 2026-11-28에는 실제 Core `pack_audio_frame`으로 합성 PCM 프레임을 만든 뒤 이 모듈로 재생 상태를 진행하고, 출력한 playback_end/playback_abort를 Core Pydantic 이벤트 모델로 검증했다. 실제 WebSocket·STT·TTS 호출은 이 검사에 포함되지 않는다.

실기기에서는 기본 Context 레이트·onstatechange·pause/resume, 올바른 속도/음높이, 조각 경계와 30ms 여유, 출력 중단의 잔여음, 재생 중 질문 탭 뒤 마이크 입력, 마지막 소리 이후 완료 통지를 확인한다. 선형 보간은 Probe와 같은 방식으로 PC에서 값/길이를 검증했으며 청취 품질은 별도다. onended가 오지 않으면 완료를 추정해 보내지 않는다.

근거: [현재 Audio–Core 계약](../../docs/audio-core-handoff.md), [팀원 Probe 자료](https://app.notion.com/p/4269bf34cd29806fa668c5738a41f183), [Rokid Web Audio](https://open.rokid.com/aiui/api/media/web-audio?lang=en-US&version=0.20.0).
