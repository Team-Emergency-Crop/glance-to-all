# AIUI 안경 앱 — 기본 STT → Core RAG·LLM → Core TTS

탭 질문·Core 음성 재생과 선택적 카메라 프레임 업로드를 연결한 AIUI 에이전트다. 탭으로 인식을 시작하고 다시 탭해 질문 전사를 제출한다.
Core가 기존 턴에서 RAG와 TTS를 실행하고, 안경은 기존 WAV 출력 모듈로 듣는다.
`core_stt`로 패키징하면 기존 PCM 입력을 같은 출력·기록 코드와 비교할 수 있다. 추가 패키지 설치는 없다.

## 화면과 앱의 구분

- **안경 AIUI 앱 화면**: 안경 디스플레이에 이 프로젝트의 `pages/index/index.ink`를 표시한다.
  기본(`HUD_MODE = "demo"`)은 시연용 화면이다. 좌측 상단에 Vision이 RECOGNIZED로 확정한 작품명, 우측 하단에 자막(켰을 때),
  맨 아래에 현재 턴 한 줄(예: 작품 보는 중·작품 해설 중·듣는 중·답변 중)과 턴 번호·비전 상태만 보인다.
  `HUD_MODE = "debug"`(패키징 `--debug-hud`)는 연결·입력·출력 상태, 질문 전사, 세션 ID, 기록 수와
  질문·입력 취소·재생 중단·기록 저장 버튼이 있는 기존 상세 화면이다.
- **Hi Rokid 앱 화면**: 휴대폰/태블릿에서 안경 연결과 개발자 리소스 업데이트에 사용한다.
  이 프로젝트는 Hi Rokid 앱에 질문 화면이나 조작 버튼을 추가하지 않는다.
- **Studio 화면**: PC 웹에서 코드 편집·Preview·패키징에 사용한다. Preview는 안경 AIUI 앱 화면을 시뮬레이션한다.

현재 연결한 물리 조작은 안경테 탭/Enter의 질문 시작·제출과 길게 누르기의 해설 자막 켜기/끄기다. 안경 화면에 표시한 나머지 버튼의
기기 내 포커스·선택 방법은 실기기 검증이 필요하며, 스와이프에는 아직 배정하지 않았다.

## 조작과 준비

- 안경테 탭/Enter: 질문 시작, 다시 탭하면 인식을 종료하고 확정 전사를 한 번 제출한다.
- 인식이 먼저 끝나면 ‘인식 완료 · 탭해 제출’에서 기다린다. 자동 제출하지 않는다.
- 상세 화면(`debug`)에 입력 취소·재생 중단 버튼을 제공한다. 스와이프 배정은 통합 앱에서 결정한다.
- 안경테 길게 누르기: 해설 자막 켜기/끄기(기본 꺼짐). 길게 누르면 `GlobalHook`와 `onVoiceWakeup('assistant')`가 함께 오므로
  wakeup 하나만 토글에 쓰고 기본 어시스턴트는 막는다. 1초 안에 다시 온 wakeup은 같은 누름으로 보고 `[gta-key]` 로그를 남긴다.
  켜면 화면 우측 하단(시연용 화면은 턴 줄 위, 상세 화면은 기록·세션 두 줄 자리)에 지금 재생 중인 TTS 구절을 보여 주고, 턴이 끝나거나 중단되면 지운다.
  구절은 Core 음성 헤더의 `text`에서 온다([클라이언트 이벤트 계약](../../contracts/client-events/README.md)).
- 첫 탭부터 15초 안에 두 번째 탭이 없으면 질문을 버린다.
- 기본 `aiui_stt`는 두 번째 탭 뒤 최종 인식 결과와 `end`를 최대 15초 기다린다. 이 시간은 녹음 제한과 별개이며, 결과·종료 확인 전에 제출하지 않는다. `core_stt`의 기존 15초 전체 입력 제한은 유지한다.
- `config.js`의 `EARLY_SUBMIT = true`(기본)는 중간 인식 결과를 함께 받아, 두 번째 탭 뒤 확정+중간 전사를 제출하고 인식을 중단한다. 탭할 때 전사가 아직 정리되지 않았으면(중간 결과가 남았거나 한자가 섞임) 확정되거나 `STABLE_MS`(기본 250ms) 동안 바뀌지 않을 때 보내고, 0.6초가 지나도 정리되지 않으면 기존처럼 최종 결과를 기다린다. 아직 전사가 없으면 기존처럼 최종 결과를 기다린다. 중간 결과를 거부하는 호스트는 확정 결과만으로 다시 시작하고 `interim_unsupported`를 남긴다.
- `ACK_CUE = true`(기본 `false`)는 사용자 질문의 첫 답변 음성이 도착하는 순간 앱에 내장한 짧은 "네," 음성을 먼저 재생하고 답변을 그 뒤에 잇는다. 스트리밍 TTS의 짧은 첫 조각 뒤 공백이 "네," 재생 시간 안에 들어가 끊김이 줄어든다. `"tap"`은 제출하는 탭에서 재생하고, `false`는 끈다. 빈 질문·취소·자동 해설에는 재생하지 않는다.
- `HOLD_FIRST_MS`(기본 700, 0이면 끔)는 턴의 첫 음성 조각을 다음 조각이 오거나 턴이 끝나거나 이 시간이 지날 때까지 붙잡아, 스트리밍 TTS의 짧은 첫 조각 뒤 공백("작- 품")을 없앤다. 첫 소리는 그만큼 늦어진다. 실험 조건(`early_submit`·`ack_cue`·`hold_first_ms`·`stable_ms`)은 `client_metrics.counts`에 함께 남는다. "네,"를 켜면 재생 시점은 `stop_to_cue_ms`로 남는다. 이 값들이 없는 이전 `config.js`는 실기기 최종 측정 설정(`ACK_CUE=false`, `EARLY_SUBMIT=true`, `HOLD_FIRST_MS=700`, `STABLE_MS=250`)을 기본으로 쓴다. 150ms에서는 인식기가 마지막 말을 내보내기 전에 제출돼 문장 끝이 잘리는 일이 잦아 250ms로 올렸다(12/8 실기기, 끝 잘림 약 19% → 10턴 중 1).
- 인식 취소 후 종료 확인은 최대 3초 기다리고, 확인할 수 없으면 재시작을 막는다. 결과 대기 시간 초과도 취소로 정리한다.
- Core 연결이 끊기면 입력·출력을 정리한다. 안경 AIUI 앱의 질문/재연결 버튼 또는 안경테 탭으로 새 세션을 만든다.
- 안경 AIUI 페이지의 `onHide`에서 연결을 닫고 `onShow`에서 재연결한다. 새 세션에서는 기존 대화·자동 제공 기록이 복원되지 않는다.
  Hi Rokid 앱을 여는 행위가 안경 AIUI 페이지의 `onHide`를 발생시킨다고 가정하지 않는다.

**작품 인식 UI는 이 에이전트에 포함하지 않는다. 카메라 촬영과 프레임 업로드만 있다.**
업로드는 기본으로 꺼져 있다. 아래 [프레임 업로드](#프레임-업로드)를 따른다.
다른 연결의 세션으로 프레임을 보내면 현재 질문의 작품 문맥이 생기지 않는다. UNKNOWN 해설 생성 정책을 우회하지 않는다.
자동 해설 WAV 수신·재생은 같은 출력 경로를 사용한다.

## 프레임 업로드

- `camera.js`가 [AIUI 카메라 촬영 모듈](../../modules/vision-capture-js/README.md)을 연결한다. 한 번의 촬영이 10초 안에
  끝나지 않으면 실패로 처리하고 카메라 인스턴스를 새로 만든다. `app.json`에는 `CAMERA` 권한이 있다.
- `config.js`: `FRAMES_ENABLED`(저장소 기본 `true`. 자동 릴리스 AIX는 이 값을 그대로 쓴다. `build-stt-agent.mjs`는 `--frames`일 때만 켠다), `FRAME_HTTP_URL`(비우면 `CORE_WS`의 `wss://host/ws/session`에서 `https://host`로 유도,
  `ws`는 `http`. 경로 접두사가 필요하면 직접 지정), `VISION_ATTENTION`(기본 `true`), `FRAME_INTERVAL_MS`(기본 1000, 최소 100).
  패키징할 때는 `--frames`, `--frame-http-url=URL`을 덧붙인다. `--no-vision-attention`이면 고정 간격 촬영(`--frame-interval-ms=N`)을 쓴다.
- `VISION_ATTENTION`이 켜져 있으면 평소 카메라를 끄고, 가속도·자이로(100Hz)로 주시(AIMING)를 판정한 동안에만 켠다.
  한 번의 주시에서 3장(결과 수신 후 200ms 간격) → 1초 → 3초 간격으로 보내고, NO_ARTWORK 2회면 그 주시에서는 멈춘다.
  주시가 끝나고 2초 안에 다시 주시하지 않으면 카메라를 끈다. 규칙은 [주시 촬영 루프](../../modules/vision-capture-js/README.md#주시-촬영-루프)를 따른다.
  판정 상태와 결과는 `[gta-vision]` 로그에만 남고 화면에는 표시하지 않는다.
- 질문 탭으로 마이크를 쓰는 동안(입력이 `idle`이 아닌 동안)은 센서·촬영 루프·카메라를 모두 끈다. 탭 순간에 끄고,
  제출·취소·실패로 입력이 `idle`로 돌아오면 다시 켠다. 고정 간격 촬영에도 같은 규칙을 쓴다.
  Vision을 켠 상태에서 탭→마이크 준비가 음성만일 때(약 1.0초)보다 1.6~3초로 늘었던 것을 줄이기 위해서다.
- 질문과 같은 `session_id`로 `POST /api/sessions/{session_id}/frames?frame_seq=N`(`image/jpeg`, 4MiB 이하)을 보낸다.
  `frame_seq`는 세션마다 0부터 증가한다. 요청이나 촬영이 진행 중이면 건너뛰고, 세션이 바뀌면 진행 중 요청을 버린다.
- 페이지 `onShow`에서 루프와 센서를 시작하고 `onHide`·`onUnload`에서 센서와 루프를 중지한 뒤 카메라를 끈다. 선명도 선별은 하지 않는다.
- 오류(HTTP 거절, 네트워크 실패, 15초 시간 초과, 크기 초과, 촬영 실패)는 페이지 데이터 `frameStatus`와
  `[gta-frame]` 로그에만 남는다. 화면에는 표시하지 않는다.
- 미확인: 이 앱에서의 실기기 촬영·음성 동시 동작, AIUI `fetch`의 바이너리 본문·`AbortController` 지원, 실제 Core 업로드.

Core에는 `question_text`를 처리하는 서버와 RAG·TTS 설정이 필요하다. `text_input: true`를
알리지 않는 서버에는 텍스트 질문을 보내지 않는다. RAG/LLM 키를 안경 코드에 넣지 않는다.

## 실제 답변을 만드는 서버 연결

```text
안경 SpeechRecognition → /ws/session의 question_text
→ Core main.py → run_transcribed_turn → 기존 RAG·LLM → 기존 Voice TTS
→ WAV 바이너리 → 안경 core-audio-output.js → 재생 완료 후 playback_end
```

안경 앱에서 Python 서버를 import하지 않는다. Core 진입점 `glance_core.main:app`은 이미 RAG를
`open_rag`로 열고 Voice를 초기화한다. 텍스트 이벤트는 `run_transcribed_turn`에 연결돼 있다.
Core 담당자가 올린 RAG·TTS 코드를 별도 서버로 다시 띄우거나 안경에 복사할 필요가 없다.

실제 연결에는 다음이 필요하다.

1. 현재 main의 Core를 실행한다. 기존 실행은 [infra 안내](../../infra/README.md)를 따른다.
   호스트 직접 실행 시에는 환경변수를 주입한 뒤 `glance_core.main:app`을 uvicorn으로 실행하며, `.env`는 자동으로 읽지 않는다.
2. 기존 Core 서버의 Voice·RAG 키와 Qdrant 설정을 그대로 사용한다. 서버의 키·DB 설정을 안경에 복사하지 않는다.
   새 worktree에서 Core를 별도로 실행할 때만 [Core 환경 예시](../core/.env.example)를 참고해 해당 실행 환경에 설정을 주입한다.
   키 없이 서버가 떠도 실제 답변이 준비됐다는 뜻은 아니다.
3. 안경에서 접근 가능한 `/ws/session` 주소를 설정한다. Compose 프록시를 통하면 보통 8080,
   Core를 직접 열면 기본 8000이다. Compose의 기본 localhost 바인딩은 안경에서 접근할 수 없으므로
   기존 외부 WSS 접속 경로나 개발 PC의 명시적인 공개 바인딩을 사용한다.
4. **같은 `session_id`로 작품 인식 프레임을 보낸다.** 프레임 업로드를 켜지 않으면,
   새 세션에서 질문만 하면 `식별할 수 없습니다.` 안내가 나온다. 작품 확정 전 RAG 해설을 만들지 않는 기존 정책이다.

`GET /api/health`의 `features.rag`·`features.voice`로 초기화 상태를 볼 수 있고, 실제 외부 호출 성공은
턴 결과로 확인한다. `transcript` 이벤트는 질문 전사이며 답변 본문이 아니다. 답변은 현재 WAV로 전달된다.
작품 확정 시 자동 해설을 시작하는 서버 정책은 유지하며, 안경은 발화 ID 없는 턴도 같은 출력·측정 경로로 처리한다.

## 패키징과 수집

### GitHub 자동 릴리스

[AIUI Release](../../.github/workflows/aiui-release.yml)는 main에 앱 또는 패키징 입력이 변경되면
공식 `@yodaos-pkg/aix-cli`로 `.aix`를 만들고 [GitHub Releases](https://github.com/Team-Emergency-Crop/glance-to-all/releases)에 배포한다.
`modules/audio-input-js`, `audio-output-js`, `core-session-js`, `vision-capture-js`와 빌드 스크립트·Node 버전 변경도 포함한다.
PR에서는 같은 테스트와 패키징만 실행하며 릴리스를 게시하지 않는다. Actions에서 수동 실행할 때는 main을 선택한다.

- 최초 버전은 `package.json`의 `1.0.0`, 태그는 `glasses-v1.0.0`이다. 이후 버전의 정본은 `glasses-v*` 태그이며 소스의 버전 파일을 매번 커밋하지 않는다.
- 이전 태그 이후 main의 앱 관련 커밋을 모아 `feat:`/`feat(glasses):`는 minor, `type!:`/`BREAKING CHANGE:`는 major, 나머지 변경은 patch를 올린다. 여러 변경이 있으면 가장 큰 증가를 한 번 적용한다. Squash merge 제목도 이 규칙을 따른다.
- 공용 모듈을 다시 묶고 배포본 `package.json`에 계산한 버전을 넣는다. Core 주소 외의 `config.js` 설정은 보존한다.
- Core 주소는 GitHub Actions repository variable `AIUI_CORE_WS`로 설정한다. 미설정 시 기존 공개 서버 `wss://gta.cspc.me/ws/session`을 사용한다. 주소에 인증정보·쿼리·fragment를 넣지 않는다. 키는 Core에 둔다.
- 릴리스에는 `.aix`, 소스 커밋과 버전이 담긴 `release.json`, `SHA256SUMS`를 첨부한다. 게시 전에는 draft로 유지하고 첨부가 끝나면 공개한다(저장소의 접근 권한은 그대로 적용).
- 같은 커밋의 재실행은 버전을 다시 올리지 않으며 게시된 바이너리를 교체하지 않는다. 실패한 draft는 재실행으로 복구한다. 관련 변경이 없는 수동 실행은 새 버전을 게시하지 않는다.

GitHub Packages에는 AIX 전용 레지스트리가 없어 다운로드 가능한 Releases를 사용한다.
이 자동화는 AIX 생성·GitHub 게시까지이며, Hi Rokid 클라우드 업로드·스토어 심사·안경 설치는 수행하지 않는다.
AIX 내부의 `VERSION`은 CLI가 생성하는 UUID이며 배포 SemVer와 별개다. 실기기 실행은 따로 검증한다.
CLI 사용법은 [Rokid 공식 문서](https://open.rokid.com/aiui/tools/cli?lang=en-US&version=0.20.0)를 참고한다.

### 로컬 실험용 프로젝트 생성

저장소 루트에서 Node 버전은 `.node-version`을 따른다. `CORE_HOST`와 `PC_IP`를 실제 접근 가능한 주소로 바꾼다.
안경의 localhost는 안경 자신이다. 아래 출력 경로는 새 폴더여야 하며 기존 폴더는 덮어쓰지 않는다.

```sh
node tools/aiui-probe/build-stt-agent.mjs ws://CORE_HOST:8080/ws/session http://PC_IP:8788/metrics .runtime/aiui-stt-agent aiui_stt
node tools/aiui-probe/collect-turn-metrics.mjs .runtime/aiui-turns.jsonl 0.0.0.0 8788
```

생성된 `.runtime/aiui-stt-agent` 폴더를 AIUI Studio에서 가져와 기존 기기 프로젝트에 패키징한다.
`apps/glasses`의 화면·앱 설정과 공용 `modules/*`를 `lib/`에 함께 묶고 `config.js`에 주소를 넣는다.
소스를 직접 열 때는 `config.js`의 주소를 먼저 설정한다. 새 프로젝트 ID 생성이나 업로드는 자동 수행하지 않는다.
`lib/`는 공용 모듈의 패키징 사본이다. 공용 모듈을 고쳤으면 `node tools/aiui-probe/build-stt-agent.mjs --sync-lib`로 갱신한다.
공개/외부 서버는 기존 배포의 WSS/HTTPS 주소를 사용한다. 수집기는 신뢰하는 실험망에서만 열고 끝나면 종료한다.
기본 호스트는 127.0.0.1이며 예시의 0.0.0.0은 안경에서 접속하기 위한 명시적 선택이다.

수집기는 실제 Core 대신 답하지 않는다. `/metrics`에 **종료된 측정 레코드만** 추가 저장한다.
클라이언트는 종료 때 전송하고, 실패 시 메모리 기록을 유지한다. ‘기록 저장’은 보관된 레코드를 재전송한다.
중복 전송은 요약에서 세션·턴/발화 ID로 제거한다. CSV는 원본 행을 그대로 내보내므로 중복 가능성을 확인한다.
메모리는 최대 200건이며 이력 교체 수를 표시한다. 자동 전송 실패가 계속되면 오래된 기록이 교체될 수 있다.
원본 기록은 `.runtime`에 두며 Git에 추가하지 않는다.

같은 조건의 기존 Core STT 기준선은 마지막 인수를 `core_stt`로 바꾸고 별도의 새 폴더로 만든다.
두 경로 모두 Core TTS·출력·측정 코드를 공유한다. 기본 TTS로 전환하는 코드는 이번 범위에 포함하지 않는다.

## 성능 지표

모든 시간 단위는 ms다. 클라이언트는 `performance.now`를 우선 사용하고, 없으면 `Date.now`로 기록하며
`client_clock`에 출처를 남긴다. 시스템 시계가 움직여 음수가 된 구간은 집계하지 않는다.
서버의 monotonic 소요 시간은 별도 `server` 필드에 그대로 보관한다. 서로 다른 기기의 절대 시각을 빼지 않는다.

| 지표 | 정의와 한계 |
| --- | --- |
| `input_ready_ms` | 첫 탭 → 입력 준비 이벤트. AIUI 인식 준비와 PCM 캡처 준비의 의미는 다름 |
| `input_to_submit_ms` | 첫 탭 → 최종 질문 송신. 사용자가 말한 시간과 두 번째 탭 대기도 포함 |
| `stop_to_submit_ms` | 두 번째 탭 → 최종 질문 송신. 인식 종료/PCM 정리 대기이며 순수 STT 추론 시간은 아님 |
| `submit_to_first_audio_ms` | 질문 송신 → 첫 유효 WAV 수신 |
| `submit_to_first_schedule_ms` | 질문 송신 → AudioContext에 계산한 최초 재생 예약 시각 |
| `receive_to_first_schedule_ms` | 첫 WAV 수신 → 최초 재생 예약. 변환·준비·예약 여유 포함 |
| `max_audio_gap_ms` | 연속 WAV 수신 사이 최대 간격. 실제 출력 무음 길이와 다름 |
| `underrun_count` | 다음 청크 예약이 이미 늦어 여유 시간을 다시 둔 횟수 |
| `server.rag_first_text_ms` | Core 검색·답변 경로 시작 → 첫 비어 있지 않은 텍스트 |
| `server.tts_first_chunk_ms` | Core 첫 구절 합성 시작 → 첫 WAV 청크 준비 |
| `server.server_first_audio_ms` | Core 턴 처리 시작 → 첫 WAV 송신 준비. 첫 탭 시각과 다름 |
| `server.stt_ms` | 기존 Core STT 경로에서만 측정. AIUI STT 경로에서는 빈 값이며 0으로 간주하지 않음 |

**최초 예약 시각은 실제 스피커 첫 소리가 아니다.** 예약 뒤 보류·장치 지연도 있을 수 있다.
말끝→실제 첫 소리, 말 시작→실제 중단 지연은 같은 외부 녹음/영상의 파형으로 별도 측정한다.
현재 자동 발화 경계 감지·상시 듣기·말로 끼어들기는 구현하지 않았다. 탭 기반 취소만 연결한다.

```sh
node tools/aiui-probe/turn-metrics.mjs .runtime/aiui-turns.jsonl
node tools/aiui-probe/turn-metrics.mjs .runtime/aiui-turns.jsonl --csv
```

첫 명령은 입력 방식·질문/자동 해설별 JSON 요약을 출력한다. 두 번째는 stdout으로 CSV를 출력한다.
파일로 저장하려면 셸의 UTF-8 출력 기능을 사용한다. p50/p95는 nearest-rank 방식이며 지표별 유효 표본 수 `n`을 함께 표시한다.
지연 백분위수에는 정상 재생 완료·WAV 1개 이상인 턴만 넣고, 전체 시도 수와 취소·폐기·오류·시간 초과·연결 끊김은
`outcomes`에 남긴다. `audio_success_rate`의 분모는 실패를 포함한 전체 시도다. 0청크 정상 종료는 음성 성공으로 세지 않는다.
재생을 마쳐도 Core에 `playback_end`를 보내지 못하면 오류로 센다. 서버 수신 확인 응답까지 측정하는 것은 아니다.
첫 WAV를 못 받은 시도는 정상 속도 표본으로 대체하지 않는다. 표본 20건 미만의 p95는 특히 제한적으로 해석한다.

## STT 정확도도 비교할 때

기본 성능 기록에는 질문 텍스트·오디오가 없다. Core의 `TURN_RECORD_DB`를 켰다면 기존 서버 기록에는 질문·답변이 저장된다.
Core의 `TTS_AUDIO_DIR`를 켰다면 서버가 보낸 TTS 음성도 저장된다(마이크 음성은 제외).
정확도 실험에서만 패키징 인수에 `--include-transcript`를 추가한다.
이때 전사가 콘솔·JSONL에 남으므로 개인 발화를 섞지 않는다. CER/WER는 정답 문장이 있어야 계산한다.

`references.json` 형식은 아래와 같으며 실제 기록의 세션·발화 ID와 맞춘다.

```json
[{"session_id":"실제 세션 ID","client_utterance_id":"실제 발화 ID","text":"이 작품은 누가 만들었나요?"}]
```

```sh
node tools/aiui-probe/turn-metrics.mjs .runtime/aiui-turns.jsonl --references references.json
```

정답이 있고 전사 수집에 동의한 레코드만 정확도 표본에 포함한다. 동의한 빈 전사도 빈 문자열로 저장해 삭제 오류로 센다.
미수집 전사를 정답으로 보거나 오류율 0으로 만들지 않는다. NFC·공백 정규화 후 CER는 공백을 제외한 문자,
WER는 공백 단위 어절로 계산하며 문장부호는 유지한다. 한국어 형태소 단위 WER는 아니다.
같은 기기·망·작품·질문 세트에서 두 입력 방식을 번갈아 반복하고, 성공률·정확도·지연 표본 수를 함께 비교한다.

## 확인

```sh
node --test modules/audio-input-js/tests/*.test.js modules/audio-output-js/tests/*.test.js modules/core-session-js/tests/*.test.js modules/vision-capture-js/tests/*.test.js tools/aiui-probe/tests/*.test.js
uv run --project apps/core --locked python -m unittest discover -s apps/core/tests -v
```

PC에서는 Core WebSocket 테스트, 가짜 SpeechRecognition·AudioContext를 사용한 실제 JS 모듈 결합,
패키징·페이지 이벤트, HTTP 측정 수집과 집계 로직을 검증한다. 실제 안경 인식·한국어 품질·AIUI Studio 빌드·실제 스피커 출력은 별도 검증이 필요하다.

근거: [AIUI SpeechRecognition](https://open.rokid.com/aiui/api/ai/speech-recognition?lang=en-US&version=0.20.0),
[app.json 권한](https://open.rokid.com/aiui/framework/open-agent-format/app-json?lang=en-US&version=0.20.0),
[Button](https://open.rokid.com/aiui/components/form-components/button?lang=en-US&version=0.20.0),
[입력 계약](../../contracts/client-events/README.md), [Core 연동](../../docs/audio-core-handoff.md).
