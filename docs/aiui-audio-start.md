# AIUI Audio 시작: Studio·안경테 탭·Core 연결

현재 `apps/glasses`의 **AIUI 기본 STT → Core RAG·LLM → Core TTS** 실행과 성능 수집은
[안경 앱 README](../apps/glasses/README.md)를 따른다. 아래 PCM 입력 예시는 기존 Core STT 경로다.

2026-11-28 기준. [팀원 노션](https://app.notion.com/p/4269bf34cd29806fa668c5738a41f183)의 `glasses-kit.zip`(Probe 4.1) 소스와 측정 기록을 읽어 정리했다. 아래 실기기 결과는 팀원 보고이며, 이 작업에서 안경을 재측정하지 않았다.

이 문서는 Probe와 초기 PCM/WAV 연동의 작업 기록입니다. [GTA 최종 아키텍처](architecture.md)에서 AIUI STT·Core TTS의 현재 흐름과 저장소 구현 범위를 확인할 수 있습니다.

## 지금 받은 것

ZIP은 완성된 도슨트 앱이 아니라 기능별 측정 키트다.

```text
glasses-kit/
  reference/
    probe/                    ← Studio에서 불러올 프로젝트 폴더
      app.json                ← 페이지·마이크/카메라 권한
      app.js                  ← 앱 수명
      pages/index/index.ink   ← 화면·측정 코드
    probe-server/server.mjs   ← 실제 STT/RAG 대신 비프음을 돌려주는 서버
    verified-snippets.md      ← 이식할 API 코드 조각
    measurements.md           ← 팀원이 수행한 측정 기록
  skills/                     ← 파트별 참고 지침; 앱 실행 파일이 아님
```

Probe의 Enter는 질문 버튼이 아니라 전체 측정 실행에 연결돼 있다. 통합용으로 바꿀 때 기존 runAll 호출 위에 질문 기능을 중복 연결하지 않는다.

## 처음 준비하는 순서

1. ZIP을 풀고 VS Code에서 `reference/probe`를 연다. `app.json`, `app.js`, `pages/index/index.ink`의 역할을 확인한다. 코드 편집은 VS Code에서 할 수 있다.
2. 본인 계정으로 [AIUI Studio](https://aiui-global.rokid.com/)에 로그인한다. 로컬 폴더 가져오기(`Import from local folder`/`Local import`)로 **reference/probe**를 선택한다. ZIP 전체나 skills 폴더를 선택하지 않는다. 이미 프로젝트가 있으므로 새 스캐폴드 생성은 불필요하다.
3. `Code`에서 파일을 확인하고 `Device Simulation`의 `Preview`로 화면·Temple Controls를 확인한다. Probe는 탭하면 마이크·카메라·서버 측정까지 시도하므로 모든 항목 성공을 기대하지 않는다. 시뮬레이터 성공은 안경 PCM·스피커·센서 검증을 대신하지 않는다.
4. 서버 실험은 `reference/probe-server`에서 `node server.mjs`로 실행한다. Probe의 `HOST`는 팀원 사설 IP가 하드코딩되어 있으므로 테스트 서버 주소로 바꾼다. 안경에서 localhost는 안경 자신이다. 실기기에는 안경에서 접근 가능한 PC 주소가 필요하다. 이 서버는 실험용이며 실제 Core의 입력 검증·취소·답변 생성을 대신하지 않는다.
5. 수정 소스는 Git 브랜치와 커밋으로 공유한다. 실기기 배포는 안경을 가진 팀원이 기존 Studio 프로젝트에서 `Build & Review → Package AIX`(기존 화면에서는 Repackage and Save)를 수행하고 Hi Rokid의 `설정 → 개발자 → 안경 리소스 업데이트` 후 실행한다. 연습용 프로젝트와 팀의 배포 프로젝트 ID를 구분한다.

계정 비밀번호를 공유할 필요는 없다. 본인 계정은 화면 확인에 쓰고, 팀원은 공유받은 소스를 안경에 연결된 기존 프로젝트에서 패키징하면 된다. 지금 필요한 것은 소스 버전과 배포 담당을 맞추는 것이다.

공식 절차: [Studio QuickStart 0.20](https://open.rokid.com/aiui/guide/quickstart/quickstart?lang=en-US&version=0.20.0).

## 질문 입력은 안경테 탭으로

여기서 '버튼 방식'은 화면 버튼만 뜻하지 않는다. **안경테 탭도 같은 질문 시작/제출 명령**에 연결할 수 있다.

| 조작 | 첫 버전 동작 | 근거/제약 |
| --- | --- | --- |
| 안경테 한 번 탭 | 대기 중이면 녹음 시작, 녹음 중이면 제출 | Probe가 `onKeyDown`의 `Enter`를 받는 코드와 관측을 제공 |
| 길게 누르기 | 해설 자막 켜기/끄기(질문 동작과 무관) | 팀원 기록에서 `GlobalHook`와 `onVoiceWakeup('assistant')`가 함께 발생. wakeup 하나만 토글에 쓰고 1초 안의 반복은 무시 |
| 스와이프 | 첫 버전에서는 화면 이동 등 기존 동작 유지 | ZIP에 방향별 매핑 실측이 없음. 실제 `code`·down/up·중복 이벤트를 확인한 뒤 취소 등에 배정 |

첫 탭에서 기존 재생을 중단하고 녹음 준비를 시작한다. **'녹음 중' 표시 뒤 말하고 다시 탭**해 제출한다. 길게 누르고 있는 동안만 녹음하는 방식은 이번 구현 범위가 아니다.

[`createButtonSpeechInput`](../modules/audio-input-js/README.md)의 input 인스턴스를 페이지가 `this.input`에 보관했다고 할 때, 기존 이벤트 핸들러에 합칠 부분은 다음과 같다. `canAskQuestion()`은 통합 앱이 제공하는 질문 허용 조건이다.

```js
onKeyDown(event) {
  if (!event || event.code !== 'Enter') return;
  event.preventDefault();
  if (event.repeat || !this.input) return;
  const state = this.input.snapshot().state;
  if (state === 'idle' && this.canAskQuestion()) void this.input.start();
  else if (state === 'starting' || state === 'recording') this.input.submit();
},
onKeyUp(event) {
  // 기본 Enter 활성화가 추가 tap으로 전달되는 것을 방지. 여기서 다시 submit하지 않는다.
  if (event && event.code === 'Enter') event.preventDefault();
},
```

실기기에서 repeat가 없는 중복 keydown이 생기면 로그로 확인한 뒤 중복 억제를 추가한다. 같은 명령을 `bindtap`, `onKeyDown`, `onKeyUp` 모두에 연결하지 않는다. onHide/onUnload와 연결 상실에는 모듈의 cancel/dispose/disconnect를 연결한다. 길게 누르기를 추가한다면 wakeup과 키 이벤트 중 명령을 발생시키는 경로를 하나로 정하고 기본 어시스턴트 처리를 함께 맞춘다.

공식 이벤트 설명: [Events 0.20](https://open.rokid.com/aiui/framework/open-agent-format/page/events?lang=en-US&version=0.20.0). 공식 key-up 지원과 팀원 안경의 실제 발생 순서는 별도로 확인한다.

## Web에서 가져올 것과 바꿀 것

```text
안경테 탭 → AIUI 녹음기 → JS 입력 모듈 → 공용 Core WebSocket
                                           ↓
                                  Core STT → RAG → TTS
                                           ↓
안경 스피커 ← AudioContext 재생 ← WAV 검사·리샘플·재생 상태 관리
```

- 가져올 정책: 같은 세션 사용, 발화/턴 식별, 취소, 오래된 응답 폐기, 순서 검사, 정상 최종 재생 완료만 playback_end.
- 바꿀 기기 부분: Web 마이크/VAD 대신 AIUI RecorderManager+탭, 출력은 기본 AudioContext의 실제 sampleRate로 리샘플. Core STT/TTS와 일반 질문 계약은 유지한다.
- 입력 모듈은 PC에서 미리 구현했다. 통합 앱은 녹음기, 검증된 공용 연결, 이전 출력 중단, 발화 ID 생성, 화면 상태를 연결해야 한다. 별도 Audio용 세션을 만들지 않는다.
- 출력용 [JS 모듈](../modules/audio-output-js/README.md)을 구현했다. WAV·세션·순서 검사, 기본 Context 리샘플, 최대 3개 예약, 취소·보류·완료 처리를 PC에서 검증했다. 공용 연결과 수신 분기는 [세션 모듈](../modules/core-session-js/README.md)로 구현했다. 이 기록 작성 시점에는 AIUI 앱 화면·탭 연결과 실기기 검증이 남아 있었다. 이후 [PR #131](https://github.com/Team-Emergency-Crop/glance-to-all/pull/131)에서 초기 PCM/WAV 앱의 화면과 탭을 연결했다. Probe의 `chunk_seq === 2` 고정 판정을 쓰지 않고 turn_end의 개수와 실제 정상 ended를 함께 확인한다.

## 업데이트로 달라진 판단

- 새 Probe 4.1에서는 **작은 WASM 모듈 실행**이 확인됐다. 앞선 'WebAssembly 전역 미확인'보다 최신 관측이다. 다만 기존 Silero/ONNX·AudioWorklet 경로가 실행된 것은 아니므로 VAD 이식 완료로 해석하지 않는다.
- 음량 −45dB 방식은 팀원이 측정한 환경에서 동작한 후보다. 사용자는 버튼 우선을 선택했으므로 자동 VAD로 전환하지 않는다. 주변 사람 말·잡음·재생 중 사용자 발화는 추가 평가가 필요하다.
- 24kHz AudioContext 생성 실패, 기본 44.1kHz Context+리샘플 재생 성공이 보고됐다. 출력 구현의 출발점은 이 경로로 바꾼다. AudioPlayer에 24kHz raw를 그대로 넣지 않는다.
- '첫 소리 99ms' 기록은 흉내 서버의 비프음 실험이며 STT/RAG/TTS를 포함한 응답 지연이 아니다. 소스의 시작 시각 기록도 src.start 호출 시각이므로 실제 스피커 첫 소리 측정과 구분한다.
- 노션 아래쪽의 AudioPlayer 사용/외부 HTTPS 미확인 설명에는 이전 기록이 섞여 있다. 새 요약과 ZIP의 Probe 4.1 결과를 기준으로 삼되 실제 Core 연결은 여전히 미확인이다.

## 다음 검증

PC에서는 입력·출력 모듈 테스트를 실행한다.

```sh
node --test modules/audio-input-js/tests/*.test.js modules/audio-output-js/tests/*.test.js
```

팀원에게 전달할 빌드는 app.json·app.js·pages·사용 JS가 들어 있는 에이전트 폴더로 묶는다. 입력 모듈만 전달하면 실행 앱은 되지 않는다. 통합 앱이 준비되면 같은 커밋에서 다음을 확인한다.

1. 탭 → 녹음 표시 → 3초 발화 → 탭: speech_start 한 번, 전체 PCM 한 번, 같은 ID의 speech_end 한 번.
2. 재생 중 탭: 이전 출력 중단 뒤 사람 말이 녹음되고 이전 턴 음성이 다시 재생되지 않음.
3. 녹음 취소·15초 방치·연결 종료: 미완성 PCM을 제출하지 않고 마이크 정리. 정상 정리 뒤 다음 질문 가능.
4. 실제 Core 답변: 올바른 속도·음높이, 마지막 소리 뒤 playback_end 한 번, 취소한 출력은 정상 완료로 보고하지 않음.

로그는 코드 버전, 입력 이벤트 code/repeat/시각, 녹음 상태·바이트 수, 발화/턴 ID, 송신 이벤트 종류, 재생 완료/취소만 기록한다. 원본 녹음은 저장하지 않는다.
