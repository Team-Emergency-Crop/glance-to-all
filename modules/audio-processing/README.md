# Android Audio 사전 구현

스켈레톤 없이 검증할 수 있는 **16kHz mono PCM16LE 입력 처리**다. Android·CXR-L 의존성이 없는 Kotlin/JVM 모듈이며, PCM 처리·입력 수명·발화 경계 판정과 Silero V5의 로컬 추론을 제공한다. 실제 마이크는 나중에 연결한다. 앱이나 Maven 배포 프로젝트는 만들지 않는다.

팀의 Kotlin + CXR-L 1.0.4 + Hi Rokid + CustomView, minSdk 31 방향을 전제로 한다. 이 모듈의 빌드 성공이 해당 SDK·기기의 지원이나 호환성 검증을 뜻하지 않는다. 초기 Audio 흐름에는 글라스 버튼·IMU가 필요하지 않다.

## 실행

JDK 17을 준비한다. 첫 실행은 Gradle·Kotlin·JUnit·ONNX Runtime을 내려받는다. Android Studio·Android SDK·실기기·API 키는 필요 없다.

```powershell
cd modules/audio-processing
.\gradlew.bat test
```

macOS/Linux에서는 `sh gradlew test`를 쓴다. 결과는 `build/reports/tests/test/index.html`에서 확인한다. 기본 `test`는 합성 PCM·확률과 가짜 VAD로 검증하며 모델 파일이 필요 없다. 실제 추론 비교는 아래 `sileroTest`로 별도 실행한다. 어느 쪽도 외부 음성 API를 호출하지 않는다.

Windows의 현재 한글 사용자 경로에서 JDK 21은 `GradleWorkerMain` 로딩에 실패했고, JDK 17에서는 테스트 실행이 가능했다. 같은 오류가 나면 `JAVA_HOME`을 설치된 JDK 17 경로로 지정하고 다시 실행한다. 개인 JDK 경로는 빌드 파일에 저장하지 않는다.

## 함수가 연결되는 순서

```text
스마트폰 또는 CXR-L에서 확인/변환한 16kHz mono PCM16LE
  → AudioInputSession.accept(attempt, data, offset, length)
      → Pcm16Framer.push → AudioInputProcessor.process(frame)
      → Float32 변환 → FrameVad.process → 현재 프레임의 VadDecision
      → UtteranceBuffer.begin / append / confirm / finish
  → AudioInputEvent (후보 시작 / 확정 / 완료 PCM / 폐기)
  → 완료된 raw PCM을 앱 공용 Core 연결로 전달
```

- `Pcm16Framer.push`: SDK 청크가 샘플 중간에서 잘려도 이어 붙인다. 지정한 바이트 구간을 복사해 SDK가 배열을 재사용해도 안전하다. 결과 프레임은 각각 독립 배열이다. 내부 미완성 버퍼는 최대 1,023바이트지만 반환 목록 크기는 받은 청크에 비례한다.
- `Pcm16.toFloatSamples`: signed little-endian PCM16을 VAD용 Float32 값으로 바꾼다. 형식 감지·리샘플링·NS·AEC는 하지 않는다.
- `UtteranceBuffer.append`: 대기 중에는 최근 25프레임(800ms)을 보관한다. 후보가 시작되면 앞 여유와 이후 프레임을 모으고, 총 480,000바이트(15초)를 넘으면 전체 발화를 폐기한다.
- `begin`: 후보 첫 프레임을 append하기 **전에** 부른다. 이전 800ms를 복사하므로 같은 앞 여유를 바깥에서 다시 붙이지 않는다.
- `confirm`: VAD의 최소 발화 조건 충족 시 호출한다. 실제 후보→확정 전환에서만 true이므로 호출부는 이때 한 번 발화 시작을 처리할 수 있다. 최소 발화 판정 자체는 이 모듈이 하지 않는다.
- `finish`: VAD 종료 시 호출한다. 확정된 정상 발화만 raw PCM으로 반환하고 초기화한다. 짧은 오탐·상한 초과·빈 발화는 null이며 제출하지 않는다. 말끝 무음도 입력한 만큼 보존한다.
- `cancel`: 오탐, 입력 정지/오류 또는 세션 무효화 때 호출한다. 앞 여유와 진행 발화를 버린다. 입력 소스 종료 시에는 framer의 `reset`도 함께 호출한다.
- `Pcm16.toWav`: 유효한 15초 이내 발화에 WAV 헤더를 붙여 녹음 확인에 쓴다. Core 일반 입력에는 WAV가 아닌 raw PCM을 보낸다.

프레임 단위로만 쌓으므로 468프레임(14.976초)은 허용하고 469프레임(15.008초)에서 폐기한다. 앞 여유와 말끝 대기도 이 상한에 포함된다. 상한에 도달하면 `LimitExceeded(wasConfirmed)`를 한 번 반환하고 앞 여유·진행 발화를 비워 즉시 `IDLE`로 돌아간다. 기존 발화의 `finish`를 기다리지 않고 다음 프레임부터 새 후보를 받을 수 있다.

이는 Web의 `vad.ts`가 상한 프레임을 폐기하고 VAD를 초기화해 다음 프레임부터 감지하는 복구 정책에 맞춘 것이다. 긴 소음 때문에 자연 종료가 오지 않아도 입력이 막히지 않는 대신, 계속 말하던 뒷부분이 새 후보가 될 수 있다. 이 모듈은 실제 보관한 앞 여유만 길이에 포함하므로, 앞 여유가 부족한 초기 구간까지 Web과 상한 도달 프레임이 완전히 같다는 뜻은 아니다.

## 나중에 스켈레톤에 붙이는 예

`AudioInputProcessor`는 프레임 처리 순서를 구현한다. `FrameVad`는 실제 모델을 연결할 작은 접점으로, **공용 DeviceAdapter나 서버 API 정의가 아니다**. 입력 경로의 샘플레이트·채널·인코딩을 확인하고 필요한 변환을 한 뒤 호출한다.

```kotlin
val framer = Pcm16Framer()
val processor = AudioInputProcessor(vad) // vad: SileroVad 또는 테스트용 FrameVad
for (frame in framer.push(data, offset, length)) {
    val events = processor.process(frame)
    // 다음 프레임 전에 events를 순서대로 앱의 입력/전송 담당에 전달한다.
}
```

`FrameVad.process`는 현재 512샘플에 대한 `VadDecision(startsSpeech, confirmsSpeech, endsSpeech)`를 동기적으로 반환한다. `SileroVad`는 모델 추론 후 `SpeechBoundaryDetector`에 확률을 전달해 이 결정을 만든다. 콜백을 나중에 보내거나 이전 프레임의 시작을 뒤늦게 보고하는 다른 모델은 이 계약에 맞춘 별도 연결이 필요하다. 한 프레임에 시작·확정·종료가 함께 있어도 이 순서로 처리한다.

`CandidateStarted`는 로컬 후보 시작이다. `SpeechConfirmed`에서 일반 `speech_start` 또는 해설 보류용 `candidate_start` 경로를 선택한다. `UtteranceReady.pcm`만 정상 발화로 제출한다. 미확정 종료는 `Discarded(TOO_SHORT, false)`다. 대기 중 확정/종료는 무시하며, 같은 발화의 중복 확정은 한 번만 통지한다.

상한 프레임에서는 `Discarded(LIMIT, wasConfirmed)`만 반환한다. 확정·종료 판단을 무시하고, 추론 반환 후 `FrameVad.reset()`을 호출해 다음 프레임 전에 모델 메모리와 발화 경계 상태를 초기화한다. 캡처는 유지한다. 일반 경로는 아래 `SpeechInput`의 `speech_misfire` 요청으로, 후보 경로는 호출부의 `candidate_cancel`로 서버 입력을 닫는다. `wasConfirmed`는 로컬 확정 상태이며 서버 수락을 의미하지 않는다. 일반 발화 ID는 `SpeechInput`, 실제 송신 성공 여부는 앱이 소유한다.

추론·초기화 오류는 예외를 그대로 전달하고 진행 음성을 버린다. 이후 같은 processor는 입력을 거절한다. 호출부는 열린 서버 입력을 정리하고 처리기를 폐기해야 한다. 상한 시 reset이 실패하면 `Discarded` 이벤트 대신 예외가 전달되므로 오류 경로에서도 정리가 필요하다. 자동 재시작·장치 해제·VAD 자원 해제는 구현하지 않았다. 잘못된 프레임 크기는 추론 전에 거절하여 기존 후보를 훼손하지 않는다.

`AudioInputProcessor`와 `AudioInputSession`은 thread-safe하지 않다. SDK 콜백과 직렬 추론 사이에는 아래 `AudioInputQueue`를 사용한다. 큐가 유효 PCM 구간 복사·적체 상한·중지 요청을 처리한다. `AudioInputSession`을 사용하면 시도 식별자 검사는 모듈 안에서 수행한다. 어댑터는 콜백을 등록할 때 발급받은 식별자와 큐를 캡처하고, 늦은 콜백에 현재 식별자나 새 큐를 다시 붙이지 않아야 한다.

## 입력 시작·중지·재시작

`AudioInputSession`은 입력 시도와 프레임/발화 버퍼를 소유한다. SDK나 Core 세션은 소유하지 않는다. 상태 변경과 반환값은 동기식이며 실제 SDK 준비·종료의 완료는 어댑터가 통지한다.

```text
IDLE / ERROR → start(sourceReady=true) → STARTING
  → prepared(attempt, freshVad) → AWAITING_PCM
  → 첫 완전한 프레임 처리 성공 → RUNNING
STARTING / AWAITING_PCM / RUNNING → stop 또는 fail → STOPPING
  → stopped(attempt) → IDLE (정상 중지) / ERROR (입력 오류)
  → stopped(attempt, cleanupError) → BLOCKED (재시작 금지)
```

- `start`는 준비 조건이 충족되고 이전 입력 정리가 끝났을 때만 새로운 `Attempt`를 반환한다. 중복 시작·정리 중 시작은 null이다. `sourceReady`는 어댑터가 판단한다. CXR-L에서는 글라스 화면 준비를 포함하며 스마트폰 경로에 글라스 조건을 적용하지 않는다. 공용 Core 준비 여부 등 관람 조건은 앱 통합부가 추가로 확인한다.
- 발급받은 시도로 캡처와 새 VAD를 준비한 뒤 `prepared`를 호출한다. 성공해도 PCM을 받았다는 뜻은 아니다. 완전한 1프레임 처리 후에만 `RUNNING`이 된다. 준비 중 PCM은 처리하지 않으므로 어댑터는 VAD 준비·`prepared` 성공 뒤 PCM을 전달하도록 순서를 맞춘다.
- `accept(attempt, data, offset, length) { event -> ... }`는 프레임 조립과 처리, 이벤트 순서 전달을 수행한다. 콜백에서 중지하면 같은 청크의 나머지 이벤트·프레임도 중단한다. 오래된 시도의 PCM은 형식 검사·VAD 실행 전에 무시한다. 반환 이벤트를 비동기로 다시 전달한다면 그 큐에서도 시도 유효성을 검사해야 한다.
- `stop`은 즉시 입력을 차단하고 미완성 프레임을 비우며, 앞 여유·진행 발화를 가진 처리기를 버린다. 부분 발화를 제출하지 않는다. 정리할 `Attempt`를 반환하며 중복 stop도 같은 시도를 반환한다.
- `fail(attempt, error)`는 현재 시도의 SDK/준비 오류를 기록하고 stop한다. `accept` 안의 추론·초기화·잘못된 PCM 구간·이벤트 소비 오류도 STOPPING으로 바꾸고 예외를 전달한다. 호출부는 예외를 받아 실제 정리를 실행해야 한다. 오래된 시도의 오류는 무시한다.
- 어댑터가 캡처 정지, 진행 중 준비 작업 완료/취소와 늦게 얻은 자원 해제, VAD 해제를 모두 확인한 뒤 `stopped`를 호출한다. 준비 중 취소된 시도의 `prepared`는 false이며, 이때 전달한 VAD/캡처 자원도 어댑터가 해제해야 한다. `stopped`를 먼저 호출해 새 시도와 이전 자원의 수명이 겹치게 하면 안 된다.
- 정리가 실패하면 `BLOCKED`가 된다. 새 관리자를 만들어 이를 우회하지 말고 통합부에서 전체 세션 종료와 실제 자원 회수를 처리한다. 정리가 성공한 입력 오류는 명시적으로 `start`해 복구하며 새 framer·processor와 새 VAD를 사용한다. 자동 재시작은 하지 않는다.

SDK 준비/첫 PCM·수음 중 무수신의 시간 제한 판단은 아래 `AudioInputWatchdog`가 제공한다. 타이머 실행·준비 조건 상실/장치 해제 감지·실제 캡처 정지·모델 해제는 어댑터가 연결한다. 비동기 입력 큐의 상한은 아래 `AudioInputQueue`가 담당한다. 이 관리자가 마이크를 직접 켜고 끄는 것은 아니다.

Web과 맞춘 범위는 입력 오류 후 정리→명시적 복구, 이전 시도 차단, 발화 상한 시 캡처 유지다. 통합부는 stop/fail 때 `SpeechInput.stopInput(attempt)`의 미완성 입력 종료 요청을 처리하고, 이미 제출한 질문·Core 연결·응답 재생을 유지한다. 후보 경로는 별도 `candidate_cancel` 연결이 필요하다. **실제 서버 연결은 앱 담당이다.** 최초 관람 시작 실패·Core 끊김 때 관람 전체 종료와 정리 실패 처리 역시 통합부의 책임이다.

## 입력 큐: SDK 콜백과 추론 분리

`AudioInputQueue(session, attempt, maxOutstandingFrames = 8)`는 **prepared가 성공한 입력 시도마다 새로 생성**한다. SDK 콜백은 `offer(data, offset, length)`만 호출하고, 별도 Audio 작업 스레드 하나가 `run(onEvent)`를 실행한다. `run`은 입력이 없으면 대기하고 stop/fail 때 끝나는 **블로킹 함수**다. UI·SDK 콜백 스레드에서 실행하거나 PCM마다 실행 작업을 추가하지 않는다. 큐는 스레드·Executor를 직접 생성하지 않으므로 실제 앱의 작업 스레드 소유권은 어댑터에 남는다.

```text
SDK 콜백 → queue.offer → 복사·1024바이트 프레임 조립·최대 8프레임
Audio 작업 스레드 → queue.run → session.accept → VAD → 발화 이벤트
UI 중지 / SDK 오류 → queue.stop / queue.fail → 대기 해제·추론 종료 대기
  → run 반환 또는 예외 → 실제 캡처·모델 정리 → session.stopped(attempt)
```

- 처리 중인 프레임을 포함해 기본 **8프레임(256ms)**까지 허용한다. `maxOutstandingFrames`는 양수이며 입력 시도마다 설정한다. 기본값은 실측 없이 변경하지 않았다. SDK의 홀수 바이트 청크를 위해 불완전한 마지막 프레임 최대 1,023바이트는 별도로 보관한다. 이는 메모리/적체 상한이지 벽시계 시간 제한은 아니다.
- `offer`는 유효 구간을 반환 전에 복사한다. 배열을 SDK가 재사용해도 영향을 받지 않는다. 상한 검사는 복사 전에 하며, 큰 청크를 일부만 받지 않는다. 새 청크로 완성되는 프레임이 설정 한도(기본 8개)를 넘으면 `false`, `failure=OverflowException`이 된다. 이미 받은 대기 프레임·부분 프레임도 폐기하며 해당 입력 시도를 종료한다. 한도와 같은 개수는 허용한다.
- 잘못된 offset/length 역시 `false`와 오류 상태로 처리한다. `false`면 캡처 중단·정리 절차를 시작해야 한다. 이미 닫힌 큐의 늦은 PCM은 구간 검증 전에 무시한다. `failure == null`인 `false`는 정상 stop 이후의 거절일 수 있다.
- `stop`, `fail`, `offer`와 큐 상태 조회는 다른 스레드에서 호출할 수 있다. `run`은 한 번만 호출한다. 한 큐를 재시작하지 말고 새 Attempt·VAD·큐를 만든다.
- stop/fail은 다음 프레임 처리를 차단한다. 실행 중인 추론은 강제 종료하지 않으며 반환된 이벤트를 큐의 유효 상태로 검사한다. 이미 전달을 시작한 콜백은 끝날 수 있으므로 **run이 끝나기 전 VAD를 close하거나 session.stopped를 호출하지 않는다.** 이벤트를 다른 비동기 큐에 넘기면 그 소비 지점에서도 Attempt를 검증한다.
- `run`이 끝날 때 session을 STOPPING으로 바꾸고, 오류가 있으면 session에 기록한 뒤 작업 스레드에서 같은 예외를 던진다. 어댑터는 예외를 처리하고 실제 자원을 정리한다. `run` 중에는 `session.accept/stop/fail/stopped`를 다른 스레드에서 직접 호출하지 않는다. 중지·장치 오류는 큐에 전달한다. `session.stop(attempt)`는 이전 시도의 종료가 새 입력을 끊지 않도록 식별자를 검사한다.

연결 예시의 SDK 등록·작업 스레드 실행·실제 자원 정리는 앱 스켈레톤에서 채울 부분이다.

```kotlin
// session.start → 새 VAD 준비 → session.prepared 성공 후:
val queue = AudioInputQueue(session, attempt)
// SDK PCM 콜백: queue.offer(data, offset, length)
// SDK 오류 콜백: queue.fail(error)
// UI 중지 요청: queue.stop()  (run과 같은 작업 스레드에 요청을 쌓지 않는다)

// 별도 Audio 작업 스레드에서 한 번 실행:
try {
    queue.run { event ->
        // 기존 AudioInputEvent를 순서대로 전달. 콜백에서 종료를 원하면 queue.stop().
    }
} catch (error: Exception) {
    // 입력 오류 표시, 열어 둔 미완성 서버 입력 정리.
} finally {
    // 캡처와 진행 중 준비 작업을 완전히 정리하고 VAD를 해제한다.
    // 완료 후 session.stopped(attempt, cleanupError)를 호출한다.
}
```

입력 오류는 기존 계약대로 미완성 발화만 취소하며 이미 제출한 질문·Core 연결·재생을 닫지 않는다. 큐 자체는 Core 이벤트를 전송하지 않는다. **15초 발화 상한은 감지를 계속하지만, 입력 큐 초과는 입력 시도를 끝낸다.** SDK 한 번의 콜백이 기본 한도인 256ms보다 큰 음성을 묶어 주는지도 실기기에서 확인해야 한다. 이 경우 추론 속도와 별개로 초과할 수 있으므로 실제 청크 크기·간격과 `outstandingFrames`를 측정한 뒤 상한을 조정한다.

## 준비·첫 PCM·무수신 시간 제한

`AudioInputWatchdog(preparationTimeoutMs, firstPcmTimeoutMs, pcmGapTimeoutMs)`는
스레드 안전한 시간 판단 API다. 실제 시간값의 근거가 아직 없으므로 세 값은 앱이 양수 밀리초로
명시한다. 기본 큐 한도 8·VAD 임계값·15초 발화 계약은 바꾸지 않는다.
기본 시계는 단조 증가하는 `System.nanoTime`이며 테스트에서는 가짜 시계를 주입한다.

| 호출 | 의미 |
| --- | --- |
| `start(attempt)` | `session.start`가 성공한 시도에 준비 제한 시간 시작. 활성 시도의 중복 시작은 거절 |
| `prepared(attempt)` | `session.prepared` 성공 후 첫 PCM 대기로 전환. 준비 제한 시간을 이미 넘겼으면 false이며 뒤늦은 모델 준비로 시간을 연장하지 않음 |
| `pcmReceived(attempt, byteCount)` | 형식을 확인한 실제 입력 바이트 수를 전달. 가변/홀수 청크를 누적해 완전한 1,024바이트가 생길 때 첫 PCM 대기를 끝내고 무수신 시간을 갱신. 빈 값·부분 조각만으로는 연장하지 않음 |
| `check(attempt)` | 현재 단계 제한에 도달하면 `TimeoutException(stage)`를 시도당 한 번 반환. `PREPARING`·`FIRST_PCM`·`PCM_GAP` 구분 |
| `stop(attempt)` | 정상 중지·다른 입력 오류 시 타이머 판단 취소. 이전 시도의 stop/PCM/prepared/check는 새 시도에 영향 없음 |

무수신은 음성 확률이나 발화 유무가 아니라 **완전한 PCM 프레임 도착 여부**다. 무음 프레임도
정상 수신이다. 추론 완료 시각을 입력 도착 시각으로 사용하지 않는다. 첫 PCM은 완전한 프레임이
도착했다는 의미이며 `session.RUNNING`은 그 프레임의 추론까지 성공했다는 의미다.
제한에 도달한 뒤 들어온 prepared/PCM도 false이며, 앱은 즉시 `check`로 남은 오류를 회수한다.
감지/처리 지연에는 앱의 polling 주기와 스케줄링 지연이 더해진다.

앱 연결 순서:

1. `session.start` 성공 → 같은 Attempt로 `watchdog.start` → 새 VAD 준비.
2. `session.prepared` 성공 → `watchdog.prepared` 성공 → 새 큐와 `SpeechInput.startInput` 준비 → 캡처 시작.
   watchdog가 준비를 거절하면 해당 시도를 실패 처리하고 확보한 VAD도 실제로 해제한다.
3. SDK 콜백에서 입력 형식·유효 구간과 원래 Attempt를 확인하고 `watchdog.pcmReceived` → `queue.offer` 순으로 호출한다.
   watchdog가 false면 해당 PCM은 큐에 넣지 않는다. `check`의 오류가 있으면 입력 실패 처리한다.
   offer가 false이면 watchdog도 중지하고 큐 오류/정상 중지에 맞게 정리한다.
4. 추론 worker와 별개인 앱 타이머에서 `watchdog.check(attempt)`를 호출한다. PCM 콜백·타임아웃 확인과
   실패 적용은 같은 입력 조정 lock/직렬 소유자에서 처리한다. 타이머는 원래 Attempt를 캡처한다.
5. 시간 초과 시 실행 중인 큐에는 `queue.fail(error)`를 전달한다. 큐 실행 전 준비 단계라면 세션 소유
   스레드에서 `session.fail(attempt, error)`를 적용한다. `SpeechInput.stopInput(attempt)`의 결과를
   직렬 처리해 미제출 ID만 닫고 Core 연결과 제출 응답은 유지한다.
6. 정상 중지·다른 오류에는 `watchdog.stop(attempt)`와 앱 타이머 취소를 먼저 수행한다. worker 종료,
   캡처 종료, 진행 중 준비 작업과 VAD 해제가 모두 끝난 뒤에만 `session.stopped`를 호출한다.

watchdog는 스레드·스케줄러를 만들거나 SDK를 호출하지 않는다. **시간 초과는 정리 완료가 아니다.**
멈춘 네이티브 추론/초기화/해제를 강제 종료하지 않으며, 이 작업들이 끝나지 않으면 새 입력 시도를
시작할 수 없다. 해제 실패는 기존 `cleanupError → BLOCKED` 경로를 유지한다.
타이머·장치 어댑터·CoreClient 연결과 Android 빌드는 Core/앱 통합 담당 범위로 남는다.

## 일반 질문 상태와 앱 연결

`SpeechInput(receiver)`는 기존 `AudioInputEvent`를 일반 `speech_*` 요청으로 바꾸고 최신 발화와
Core가 발급한 턴의 대응만 관리한다. 세션·턴 발급·작품별 제공 기록은 Core가 소유한다.
Web의 `core-socket.ts`와 `core-socket.test.mjs`를 기준으로 하며 후보 발화·선행 STT는 포함하지 않는다.
`receiver`는 실제 출력 연결에서 사용하는 **동일한 AudioReceiver**다.

| 입력 | 조건과 반환 결과 |
| --- | --- |
| `CandidateStarted` | 로컬 후보만 연다. ID 생성·송신·출력 중단 없음 |
| `SpeechConfirmed` | 열린 후보의 최초 확정에서 UUID 발급. `StopPlayback` → `SpeechStart(id)` |
| `UtteranceReady` | 확정된 미제출 발화만 `SubmitSpeech(id, pcm)` 한 개. PCM은 복사하며 빈 값·홀수 길이·480,000바이트 초과 거절 |
| `Discarded` | 열린 미제출 ID가 있으면 `StopPlayback` → 같은 ID의 `SpeechMisfire`. 짧은 오탐은 결과 없음. 상한 뒤 입력은 계속 받음 |
| `stopInput(attempt)` | 해당 입력만 무효화하고 미제출 발화만 닫음. Core 연결·제출한 질문의 응답·출력은 유지 |
| `speechSendFailed(id)` | 열린 연결에서 start/submit의 실제 송신 실패 시 같은 ID를 한 번만 닫음. 다른 발화의 늦은 실패는 무시 |
| `turnStarted(turn, id)` | 최신 발화 ID만 수용. ID가 null인 자동 해설은 녹음·제출 대기 중 거절. 수용 시 receiver 활성화 |
| `turnEnded(turn, totalChunks)` | 서버 EOF와 개수를 receiver에 전달. 실제 재생 완료를 만들지 않음. 중복 EOF 무시 |
| `turnCancelled` / `turnFailed` | 일치하는 현재 결과만 폐기. `StopPlayback` 요청, 임의의 `playback_end/abort`는 만들지 않음 |
| `observePlayback()` | receiver의 현재 턴이 COMPLETED일 때 `PlaybackEnd`; ERROR일 때 `StopPlayback` + `PlaybackAbort(error, playback_error)`. 미제출 발화가 있으면 같은 ID의 misfire도 반환 |
| `stopResponse()` | 사용자 명시적 중단만 사용. 현재 발화 misfire와 현재 턴의 `PlaybackAbort(stopped, user_stop)` 반환 |

모든 상태 메서드는 **한 직렬 소유자**에서 호출한다. 입력 worker·CoreClient·출력 콜백을 그 소유자에
전달하고 `accept(attempt, event)`에는 원래 Attempt를 캡처한다. 같은 시도의 입력 이벤트는
processor가 만든 순서를 보존해야 한다. 식별자가 없는 입력 이벤트를 임의로 재정렬하거나,
오래된 이벤트에 새 Attempt를 붙여서는 안 된다. 이전 시도의 PCM·이벤트·중지 요청은 무시한다.
CoreClient가 연결 세대·세션·`seq`·JSON을 검사한 이벤트만 넘긴다. 이 모듈은 `seq`를 중복 관리하지 않는다.

앱 연결 순서:

1. `session.created`에서 `speech.connect(sessionId)`. 새 세션이면 기존 드라이버도 중단한다.
2. 새 VAD와 입력 준비 성공 후 `speech.startInput(attempt)`. 이벤트를 `speech.accept(attempt, event)`에 전달한다.
3. 반환 Action은 **즉시 순서대로 한 번 처리**한다. `StopPlayback`은 실제 드라이버를 중단한다.
   `SpeechStart`/`SpeechMisfire`는 CoreClient의 같은 이름 API에 연결한다.
4. `SubmitSpeech`는 CoreClient의 `submitSpeech(id, pcm)`에 연결한다. raw binary 한 메시지 다음
   `speech_end(id, byte_length=pcm.size)`를 보낸다. WAV·포맷 필드·session_id·새 wire 이벤트를 추가하지 않는다.
   입력은 사전에 확인/변환한 16kHz mono PCM16LE여야 한다. 바이트만으로 형식을 감지하지 않는다.
5. start/submit 송신 실패 후 연결이 열려 있으면 `speechSendFailed(id)` 결과를 처리한다.
   연결 실패면 `disconnect()`와 전체 관람 정리를 수행한다. 자동 재전송하지 않는다.
6. 수용한 `turnStarted`에서 이전 드라이버를 중단하고, 오디오는 기존 decoder → receiver로 전달한다.
   정상 청취 콜백만 `receiver.playbackEnded(chunk)`에 연결한다. 각 receive/출력 콜백/resume 뒤
   `speech.observePlayback()`을 호출하고, EOF는 `speech.turnEnded`로 전달한다.
7. `PlaybackEnd`/`PlaybackAbort`의 **반환된 turn.turnId**를 CoreClient에 전달한다. 세션 ID는
   로컬 검사용이며 wire에 붙이지 않는다. 턴 종료 결과는 한 번만 반환하므로 앱에서도 재송신하지 않는다.
8. 입력 stop/fail 요청 시 `speech.stopInput(attempt)`을 먼저 처리해 늦은 이벤트를 막는다.
   큐 종료·실제 캡처/VAD 해제 확인 후에만 `AudioInputSession.stopped`와 새 입력 준비를 진행한다.

`connect`/`disconnect`와 수신 턴 폐기는 실제 장치를 멈추지 않는다. 반환 요청도 서버 수락을 뜻하지 않는다.
입력 이벤트와 제출 결과의 `toString()`은 길이만 표시하며 PCM 원문을 출력하지 않는다.
실제 완료·보류/재개 통지가 없는 현재 DeviceAdapter에서 `write` 반환을 `playbackEnded`로 연결하면 안 된다.
후보 판별에 따른 해설 복귀, Android UI/DeviceAdapter·WebSocket·JSON 연결은 후속 통합이다.

## Core 음성 프레임·WAV 검증

`CoreAudioFrame.decode(message, parseHeader)`는 Core가 보낸 **완성된 binary 메시지 한 개**에서 헤더와 WAV를 검사하고 출력용 PCM16LE를 추출한다. 형식은 `[4바이트 unsigned big-endian JSON 길이][UTF-8 JSON][완성 WAV]`이며, 기준은 `apps/core/src/glance_core/orchestration/voice_turn.py`의 `pack_audio_frame`과 Web의 `decodeCoreAudioFrame`이다.

```kotlin
// parseCoreAudioHeader는 앱의 JSON 라이브러리로 구현할 함수다.
val audio = CoreAudioFrame.decode(message, ::parseCoreAudioHeader)
val outputRate = audio.header.sampleRateHz
val pcm = audio.pcm // 별도 복사된 mono PCM16LE. 추후 수신·재생 모듈에 전달한다.
```

JSON 파서 함수는 문자열을 `CoreAudioFrame.Header`로 바꿔 반환한다. wire의 `session_id`, `turn_id`, `chunk_seq`, `mime_type`, `sample_rate_hz`, `sample_count`, `duration_ms`를 각각 `sessionId`, `turnId`, `chunkSeq`, `mimeType`, `sampleRateHz`, `sampleCount`, `durationMs`에 대응시킨다. **JSON 구문·필드 누락·값의 원래 타입은 앱 파서에서 검사해야 한다.** 숫자 문자열을 허용하거나 소수를 정수로 잘라 넣거나 누락 필드에 기본값을 넣지 않는다. `chunkSeq/sampleCount`는 Long, `sampleRateHz`는 Int, `durationMs`는 Double이다. 선택 필드 `timings` 해석은 통합부에 남긴다.

- 헤더는 1–4,096바이트, WAV는 최대 10MiB다. 선언 길이를 먼저 검사해 비정상 크기의 복사를 막으며 UTF-8 오류도 거절한다.
- ID 길이 1–128, 비음수 안전 정수 `chunkSeq`, `audio/wav`, 8–96kHz, 양수 샘플 수와 유한한 재생 시간을 검사한다. `durationMs`와 `sampleCount × 1000 / sampleRateHz`의 허용 오차는 Web과 같은 0.01ms다. WAV 데이터 크기도 `sampleCount × 2`와 정확히 일치해야 한다.
- 현재 Core TTS의 24kHz를 그대로 보존한다. 입력 VAD의 16kHz로 변환하지 않는다. 레이트·샘플 수·길이가 서로 맞으면 Web처럼 8–96kHz 범위를 허용한다.
- RIFF/WAVE 전체 길이, 각 청크의 unsigned 길이와 홀수 길이 패딩을 검증한다. 알 수 없는 청크는 범위를 검사한 뒤 건너뛰므로 데이터 시작을 44바이트로 고정하지 않는다.
- `fmt `는 PCM 형식 1·mono·16비트여야 한다. Web 검사에 더해 byte rate와 block align도 대조하고, `fmt `/`data` 중복은 모호한 해석을 막기 위해 거절한다. 정상 Core 출력 형식은 바뀌지 않는다.
- 성공 결과는 `header`와 독립된 `pcm` 배열이다. 호출 중에는 원본 메시지를 변경하지 않는다. `Decoded`는 PCM 전체를 출력하는 자동 `toString`을 만들지 않는다. 길이·형식 오류는 `IllegalArgumentException`, 앱 파서 오류는 해당 예외로 호출부에 전달된다.

`CoreAudioFrame`은 프레임 형식만 검사한다. 아래 `AudioReceiver`가 검증된 결과의 턴·순서·중복·보관 용량과 재생 완료를 처리한다. 소켓 조립·JSON 파서·AudioTrack 연결은 앱에서 구현하며 디코딩 실패를 실제 재생 완료로 처리하지 않는다.

## 수신·재생 상태

`AudioReceiver`는 Core가 발급한 세션·턴의 **로컬 출력 상태**와 PCM 큐를 관리한다.
Android·WebSocket 의존성이 없고 실제 소리를 내거나 Core 이벤트를 전송하지 않는다.
Core의 턴 발급·취소·작품별 제공 기록을 새로 구현하는 것이 아니다.
앱 담당자는 기존 입력 연결과 별도로 아래 메서드에 수신·재생 이벤트를 연결한다.

| 앱에서 확인한 이벤트 | 모듈 호출 |
| --- | --- |
| `session.created` | `connect(sessionId)` |
| 현재 연결의 유효한 `turn_start` | `activate(Turn(sessionId, turnId))` |
| 완성 binary | `CoreAudioFrame.decode` 후 `receive(decoded)` |
| 출력 드라이버가 다음 청크를 받을 준비 완료 | `takeNext()` |
| `turn_end` | `finish(turn, totalChunks)` |
| 청크가 실제로 정상 재생 완료됨 | 전달받았던 동일 객체로 `playbackEnded(chunk)` |
| 전달한 청크의 재생 실패 | `playbackFailed(chunk)` |
| 디코딩·출력 오류(청크 객체 없음) | `fail(turn)` |
| 보류·재개 | `pause(turn)` / `resume(turn)`와 실제 출력 드라이버의 보류·재개 |
| 취소·작품 전환·사용자 중단 | `cancel(turn)`과 실제 출력 드라이버 중지·폐기 |
| 연결 종료 | `disconnect()`와 실제 출력 드라이버 중지·폐기 |

모든 메서드와 snapshot 조회는 **하나의 직렬 실행 흐름**에서 호출한다. 소켓·재생 콜백 스레드가
다르면 이 흐름으로 넘긴다. 현재 세션 판정, 제어 이벤트 `seq`, 발화 ID, 작품 문맥과 어떤 턴을
수용할지는 앱/Core 연결부가 맡는다. `activate`는 수신 PCM이 아니라 신뢰할 수 있는 최신
`turn_start`로만 호출한다. 새 연결은 Core가 새로 발급한 세션 ID를 쓴다.

- 청크 번호는 0부터 연속이다. 중복은 재생·카운터 변경 없이 무시한다. 이전 세션·턴의 음성과
  닫힌 턴의 음성도 무시한다. 번호 누락·잘못된 PCM/메타데이터·용량 초과는 해당 출력 턴을 ERROR로
  닫고 큐를 폐기한다. 앱은 이 결과에서 현재·미래 예약 출력을 즉시 중지한다.
- 최대 **256개·PCM 32MiB**는 대기와 재생기에 넘긴 청크의 합계다. `takeNext`만으로 사용량이
  줄지 않으며 실제 정상 재생 완료 또는 폐기 때 줄어든다. Web은 보관 WAV Blob 크기를 세지만
  Native는 WAV를 버리고 보관하는 PCM 크기를 센다. 드라이버의 별도 복사·디코더·수신 중 메시지
  메모리까지 포함한 프로세스 전체 상한은 아니다.
- `receive`는 수락한 PCM을 복사한다. `takeNext`의 객체는 재생 콜백 식별자이기도 하므로
  같은 객체를 콜백에 돌려주고 PCM을 수정하지 않는다. 기본 출력은 24kHz이며 헤더의 레이트를
  유지한다. 입력용 16kHz로 바꾸지 않는다.
- `takeNext`는 여러 청크를 연속해서 넘길 수 있다. 실제 드라이버가 미리 쓰기·예약하더라도
  해당 청크가 **실제로 정상 재생된 뒤**, 순서대로 `playbackEnded`를 호출한다.
  `AudioTrack.write` 반환이나 재생 예약을 완료 통지로 사용하지 않는다. 역순 완료는 ERROR다.
  중복 완료·이전 턴의 완료/오류 객체는 무시한다.
- `finish`는 총 청크 수와 실제 수신 개수를 대조한다. 일치하면 DRAINING으로 기다리고,
  모든 청크의 정상 재생 종료·빈 대기/재생 큐·보류 해제를 확인해야 COMPLETED다.
  재생이 서버 EOF보다 먼저 끝나도, 잠깐 큐가 비어도 완료가 아니다. 정상 0개 출력도 지원한다.
- 보류 중에도 수신과 EOF는 받는다. `pause`는 새 청크 전달과 완료 판정을 막고 PCM을 보존한다.
  앱은 이미 넘긴 음성도 실제로 멈춰야 하며, `resume`은 기존 재생 위치를 이어야 한다.
  현재 `DeviceAdapter`에는 보류·재개와 청크별 실제 재생 완료 통지가 없어 후속 재생 연결이 필요하다.
  `pause` 대신 `stop/flush`로 음성을 버리거나 전체 청크를 처음부터 재생하면 안 된다.

`finish`·`playbackEnded`·`resume`·`cancel`·`playbackFailed`·`fail`은 종료 전환 시에만
`Outcome(turn, state, failure)`을 반환한다. 진행 중·무효·중복 호출은 null이며 결과는 호출 즉시
처리한다. `receive`는 `ReceiveResult`를 반환하며 OUT_OF_ORDER·INVALID_AUDIO·CAPACITY가
오면 snapshot의 현재 턴·failure로 오류를 처리한다. 보류한 결과를 나중의 현재 턴에 붙이지 않는다.
COMPLETED만 `playback_end` 대상이다. ERROR는 `playback_abort(error)` 대상이며, CANCELLED는
원인에 따라 기존 Core 취소인지 명시적 중단인지 앱이 구분한다. 취소마다 무조건
`playback_abort(stopped)`를 보내지 않는다. 위 `SpeechInput.observePlayback`이 현재 결과의 중복 통지를 막고, 실제 송신은 앱이 맡는다.

세션/턴을 교체할 때 앱은 이전 드라이버 출력도 정리한다. 모듈의 `activate`·`connect`는 이전
토큰을 무효화하고 PCM 참조를 비우지만 실제 장치 소리를 멈추지는 않는다. 입력 장애만 발생한
경우 이 수신부·기존 응답 재생은 유지하는 [입력 오류 정책](../../docs/audio-core-handoff.md)을 따른다.

`AudioReceiverTest`는 가짜 출력 완료 통지와 합성 PCM으로 순서·용량·보류·취소·완료 경계를 검사한다.
별도 검사에서는 JDK WAV writer가 만든 Core 형식의 24kHz/250ms 프레임을 실제 decoder에서
수신 큐까지 전달한다. JSON 파서는 주입하며 Android·실제 Core 연결이나 실제 재생을 검증한 것은 아니다.
2026-11-26 JDK 17의 `gradlew test`로 수신 테스트 23개와 기존 65개, 총 88개를 통과했다.

## 검증 범위

2026-11-27 JDK 17에서 시간 제한 추가 후 `test sileroTest`를 실제 실행해 기본 **116개**와 실제 Silero 비교
**5개**, 실패·오류·skip 0개를 확인했다. 앞선 기본 107개(기존 88 + 질문 상태 13 + 네이티브 실패
경계/PCM 문자열 5 + 큐 설정 1)에 watchdog 7개와 입력 통합 2개를 추가했다.
시간 경계·빈/부분 청크·무음 수신·오래된 타이머·단조 시계 wraparound를 가짜 시계로 확인했다.
실제 입력 큐/세션/질문/수신 상태와 가짜 VAD·출력 완료 콜백으로 추론 중 시간 초과의 늦은 제출 차단,
정리 전 재시작 거절, 정리 후 새 시도와 정상 제출, 제출 응답 보존·정상 출력 종료 통지 1회를 확인했다.
타이머 스케줄링이나 실제 SDK/네트워크 연결을 검증한 결과는 아니다.
질문 검사는 짧은 오탐·중복 확정/제출·15초 폐기 후 즉시
다음 감지·동일 ID misfire·송신 실패·입력 재시도 중 제출 응답 유지·이전 턴 차단·EOF/실제 종료/보류
순서·완료/오류/명시적 중단 통지 1회를 확인했다. 입력→상태 연결은 실제 framer/session과 가짜 VAD로
317바이트 가변 청크·469프레임 상한을 통과시켰다. 실제 Silero는 보관된 Web 참조 데이터로 197프레임을
비교했으며 확정 1회, 최대 확률 오차 약 `3.58e-7`이었다. 새 음성을 녹음하거나 Web 참조를 재생성하지 않았다.
네이티브 실패는 주입한 LinkageError·가짜 해제 자원으로 확인했으며 실제 Android ABI 장애 시험은 아니다.

기본 테스트는 임의/홀수 청크 경계와 offset, 버퍼 재사용, signed PCM 변환, 다른 WAV reader로 헤더·내용 확인, 800ms 앞 여유, 짧은 오탐, 확정 중복, 반복 상한 후 즉시 복구, 취소·다음 발화 복구, 전체 입력 흐름을 확인한다. 취소 테스트는 IDLE의 앞 여유 삭제와 진행 발화 삭제를 나누고, 중간 finish가 결함을 가리지 않도록 한다. 연결 테스트는 가짜 VAD로 이벤트 순서, 상한 프레임의 확정·종료 억제와 reset, 이후 후보 복구, 추론/reset 오류 후 입력 차단을 확인한다. 기본 테스트는 모델 추론 없이 실행하며, 실제 추론 검증은 아래 별도 sileroTest 결과와 구분한다.

이 모듈은 PCM 입력·추론과 로컬 수신/출력 상태를 제공한다. 스마트폰 AudioRecord/AudioTrack,
CXR-L 1.0.4 연결·인증, CustomView, Android 모델 로딩, Core WebSocket, 후보 선행 STT와 AEC는
이 모듈에 없다. 앱/기기 검증은 별개다.

입력 수명 테스트는 준비 전 시작 거절, 첫 PCM 대기, 준비 중 취소, 정리 완료 전 재시작 금지, 이전 PCM/준비/오류/정리 콜백 차단, 재시작 후 앞 여유·미완성 프레임·진행 발화 혼입 방지, 이벤트 전달 도중 중지, 오류 후 복구와 정리 실패 차단을 확인한다. 가짜 준비/정리 통지로 수행하며 실제 SDK의 자원 해제 성공을 검증한 것은 아니다.

## Android 앱 연결

앱의 `settings.gradle.kts`에 복합 빌드로 추가한다. 일반 `include`는 Kotlin 플러그인 버전·저장소 설정·lockfile이 앱과 충돌해 빌드되지 않는다.

```kotlin
includeBuild("../../modules/audio-processing") {
  dependencySubstitution {
    substitute(module("glance:audio-processing")).using(project(":"))
  }
}
```

앱의 `build.gradle.kts`:

```kotlin
implementation("glance:audio-processing")
implementation("com.microsoft.onnxruntime:onnxruntime-android:1.22.0")
```

## 발화 경계와 Silero V5 추론

Silero는 모델, 추론은 모델에 음성을 넣어 확률을 계산하는 작업, 발화 경계 판정은 그 확률로 시작·확정·끝을 정하는 규칙이다. 계획상 추론 실행 위치는 **휴대폰 앱**이며 글라스 내부 DSP와 별개다. 현재는 PC JVM에서 실행한다.

`SpeechBoundaryDetector`는 Web의 `@ricky0123/vad-web@0.0.31` FrameProcessor와 `settings.ts`의 기본값에 맞춘다. `probability >= 0.3`이면 시작/음성 프레임으로 세고, 12개 음성 프레임에서 한 번 확정한다. 400/32를 내림하므로 실제 384ms이며 연속 프레임만 세는 것은 아니다. 발화 중 `probability < 0.25`이면 말끝 카운터를 늘리고 43개에서 끝낸다(1400/32 내림, 1376ms). 0.25 이상 0.3 미만 구간은 카운터를 늘리지도 초기화하지도 않는다. 0.3 이상에서 말끝 카운터를 초기화한다. 짧은 오탐도 endsSpeech를 반환하며, PCM 제출 여부는 기존 processor가 확정 상태로 판단한다.

`SileroVad(modelBytes)`는 512샘플 앞에 이전 프레임의 64샘플 문맥을 붙이고, `[2,1,128]` 순환 상태를 다음 추론에 전달한다. `speechProbability`는 마지막 추론 확률이다. 일반 발화 종료에서는 경계 카운터만 비우고 모델 기억은 유지한다. 상한/reset에서는 모델 기억·64샘플 문맥·경계 카운터를 모두 비운다. 재시작마다 새 VAD를 준비하고, 수음·추론 종료 후 소유자가 `close()`한다. 입력 텐서와 추론 결과는 매번 해제하며, 프로세스 공용 OrtEnvironment는 이 객체가 닫지 않는다. 추론 실패 후 같은 VAD 재사용은 차단한다.

네이티브 로딩·ABI 오류인 `LinkageError`는 원인을 보존한 `IllegalStateException`으로 전달해
기존 입력 정리 경로를 탄다. 추론/reset 실패 뒤 processor 재사용은 막는다. 생성 실패 시 이미 만든
옵션/세션을 정리하고, `close`는 세션 해제 실패에도 옵션 해제를 시도하며 후속 실패를 suppressed에 보존한다.
`SessionOptions`는 세션보다 먼저 닫지 않도록 함께 보관한다([공식 수명 조건](https://onnxruntime.ai/docs/api/java/ai/onnxruntime/OrtSession.SessionOptions.html)).
해제 실패는 앱이 `stopped(attempt, cleanupError)`로 전달해 재시작을 막아야 한다. 프로세스 충돌·강제 종료까지 복구하는 기능은 아니다.

의존성은 Web과 버전을 맞춘 `com.microsoft.onnxruntime:onnxruntime:1.22.0`이며 Gradle lockfile에 고정한다. 이는 **데스크톱 CPU용** 의존성이라 컴파일(`compileOnly`)과 테스트(`testImplementation`)에만 쓰며, 이 모듈에 의존하는 앱에는 전달되지 않는다. Android 앱은 같은 버전의 `com.microsoft.onnxruntime:onnxruntime-android`를 직접 추가하고 ABI·패키징·기기 실행을 확인한다. 추가하지 않으면 `SileroVad` 생성 시 클래스를 찾지 못한다. [ORT Java 문서](https://onnxruntime.ai/docs/get-started/with-java.html) · [ORT Android 설치](https://onnxruntime.ai/docs/install/#install-on-android)

모델은 기존 Web 의존성의 `dist/silero_vad_v5.onnx`를 사용한다. 확인한 SHA-256은 `2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f`다. V6나 최신 upstream 파일로 임의 교체하지 않는다. 가중치와 원본 음성은 Git에 넣지 않는다.

### 실제 Web과 비교 실행

기존 Web checkout에 package-lock에 맞는 의존성이 설치돼 있어야 한다. 아래 경로는 자신의 로컬 경로로 바꾸고 이 모듈 디렉토리에서 실행한다. WAV는 16kHz mono PCM16, 3분 이내이며 실제 짧은 발화가 있어야 한다. 자동 리샘플링하지 않는다.

```powershell
$web = 'C:\path\to\glance-to-all\apps\web'
$wav = 'C:\path\to\question.wav'
node scripts/export-web-vad-reference.mjs $web $wav build/web-vad-reference
.\gradlew.bat test sileroTest "-PsileroModel=$web/node_modules/@ricky0123/vad-web/dist/silero_vad_v5.onnx" '-PvadReference=build/web-vad-reference'
```

내보내기 도구는 실제 Web FrameProcessor로 확률 시퀀스의 경계를 계산하고, 실제 Web Silero/ORT로 녹음의 프레임별 확률과 경계를 계산한다. 출력 PCM·CSV는 무시되는 `build/` 아래에 둔다. Kotlin 검사는 모델 해시 일치, 확률 오차 0.0001 미만, 프레임별 경계 일치, reset 후 새 모델과 일치, close 후 호출 거절, 실제 모델→입력 세션→완료 PCM 흐름을 검사한다. 비교 보고서는 `build/reports/tests/sileroTest/index.html`이다. 경로나 파일이 없으면 실패하며 모델 검증을 조용히 건너뛰지 않는다.

2026-11-25 JDK 17에서 기본 65개와 실제 추론 비교 5개가 통과했다. 추가 편집한 세션·Silero 보완 테스트와 입력 큐 11개, Core 음성 프레임/WAV 검증 11개를 함께 실행한 결과다. 입력 큐는 SDK 배열 복사·홀수 청크 순서, 처리 중 프레임을 포함한 초과, 추론 도중 중지·늦은 이벤트 폐기, 캡처/추론/이벤트 오류, 대기 중 종료·작업 스레드 인터럽트, 재시작 시 이전 입력 차단을 검증했다. WAV 검증은 JDK의 독립된 WAV writer가 만든 24kHz PCM과 여러 레이트, UTF-8/길이 오류, 메타데이터 불일치, 잘림·패딩·추가/중복 청크, 최대 크기와 PCM 복사 소유권을 확인했다. 합성 확률 396프레임의 경계와 로컬 녹음 1개(197프레임)의 경계가 Web과 일치했고, 음성 확률의 최대 절대 오차는 약 `3.58e-7`이었다. 이는 제한된 회귀 비교이며 다양한 실제 한국어 질문의 정확도를 평가한 결과는 아니다.

이 비교는 Web 모델/경계 판정과의 비교다. Web 전체 입력·Core·재생의 동등성, 발화 의도/화자 구분, TTS 에코 제거, Android 속도·발열은 검증하지 않는다. 현재처럼 앞 여유가 부족한 초기 구간에서 실제 저장 길이를 세는 Kotlin과 고정 앞 여유를 예약하는 Web의 상한 도달 차이도 남아 있다.

## 팀 공유용

Audio는 버튼·IMU에 의존하지 않는 PCM 입력 기반부터 별도 브랜치에서 준비한다. 공용 연결과 실제 DeviceAdapter는 스켈레톤을 따른다. 우선 프레임 조립·앞 여유·발화 상한/폐기를 합성 데이터로 검증하고 이후 스마트폰 입력, VAD, 재생을 붙인다. 글라스에서는 CustomView 수음·안경 스피커 동시 재생·우리 TTS의 AEC를 별도로 확인한다. 스마트폰 입력에 적용한 Android AEC가 CXR-L 콜백에도 적용된다고 가정하지 않는다.

참고: [현재 오디오–Core 계약](../../docs/audio-core-handoff.md), [현재 Web VAD 설정](../../apps/web/src/vad/settings.ts), [Core 이벤트 정본](../../apps/core/src/glance_core/api/events.py).

## Rokid 실기기 리스크 대응안

Web의 발화 처리 정책을 먼저 구현하되, Web에서 동작한 결과를 글라스의 에코 억제 보장으로 보지 않는다. 이번 연결 코드는 AEC를 포함하지 않는다. **2026-11-25 Audio 준비 결정: 안경 스피커의 TTS 재유입을 허용 수준으로 줄이지 못하면 최종 대안은 휴대폰에 연결한 이어폰 출력으로 전환한다.** 아래 측정 조건은 팀 논의용 제안이며 실측 결과나 합의된 출시 기준이 아니다.

사용자가 2026-11-25 공유한 SDK 주요 기능 표는 PCM 오디오 스트림과 원격 JPEG 촬영의 조건을 **글라스 화면 준비 후**로, 밝기·볼륨 조회/설정은 **연결 직후**로 구분한다. 따라서 SDK 연결 완료만으로 Audio 시작 가능 상태를 만들지 않는다. 통합부에서 해당 준비 상태를 전달받은 뒤 수음을 요청하고, 첫 유효 PCM 수신은 또 별도로 확인한다. 표의 출처 URL·SDK 버전·준비 콜백 이름은 제공되지 않았으므로 대상 1.0.4에서의 정확한 이벤트, CustomView 화면을 닫거나 잠갔을 때 수음 유지 여부는 확인 대상이다. 여기서 화면 준비를 물리 디스플레이의 지속 점등 조건으로 단정하지 않는다.

같은 표에서 사용자 정의 양방향 명령은 Custom App 세션에서만 가능하다고 설명한다. 이는 그 명령 경로의 조건이며, CustomView의 버튼·IMU 지원 여부를 이 표만으로 확정하지 않는다. 초기 Audio는 버튼·IMU에 의존하지 않는다.

| 확인할 위험 | 첫 실험과 기록 | 실패했을 때의 대응 |
| --- | --- | --- |
| 인증/CustomView 상태에서 수음 불가 | 인증·연결·글라스 화면 준비·수음 요청·첫 PCM 콜백을 각각 기록 | 준비 전 수음 요청 방지. 통합 담당과 샘플/토큰/세션 확인. 스마트폰 경로로 모듈 개발은 계속 |
| TTS 재생 시 수음 중단 또는 출력 경로 변경 | 같은 세션에서 수음만 → 고정 TTS 동시 재생 → 재생 종료. 실제 출력 장치, 콜백 간격·바이트 수 기록 | 라우팅·오디오 포커스·SDK 제약 확인. AEC로 수음 중단을 해결하려 하지 않음 |
| 우리 TTS가 질문으로 재유입 | 사람이 말하지 않고 동일 TTS를 낮음/보통/높음 볼륨으로 반복. VAD 확정 횟수와 TTS 문구 전사 여부 기록 | 입력 경로별 AEC 검토. 임계값 조정만으로 에코를 해결했다고 판정하지 않음 |
| 에코 억제와 함께 사용자 말도 사라짐 | 같은 질문을 TTS 없이/재생 중 각각 발화. 첫음절·전사·끼어들기 지연 비교 | 에코만 있는 경우와 동시 발화 모두 개선되는 설정 선택 |
| 추론 적체·끊김 | 프레임 처리 시간, 입력 간격, 큐 길이, 끊김 뒤 복구 기록 | 구현한 AudioInputQueue를 Android 작업 스레드·SDK 콜백에 연결. 8프레임 초과 시 입력 오류로 정리; 실제 콜백 크기와 처리 속도로 한도 검증 |

초기 시험은 각 조건을 같은 문장으로 10회 반복하는 것으로 제안한다. 최소 목표는 무발화 TTS 조건에서 잘못된 질문 제출 0회이며, 실제 사용자 질문 성공률과 끼어들기 지연도 함께 보고 판단한다. 10회 통과만으로 현장 신뢰성을 보장하지 않는다. 모델·SDK·Hi Rokid·펌웨어·폰·출력 볼륨·적용한 전처리 설정을 결과와 같이 남긴다. 원본 음성은 동의한 시험 데이터만 로컬에 보관하며 Git에 넣지 않는다.

AEC 대응은 입력 경로를 나눈다. 스마트폰 `AudioRecord` 입력은 Android `AcousticEchoCanceler.isAvailable()`과 생성 결과·활성 상태를 확인한 뒤 같은 녹음 세션에서 비교할 수 있다. [공식 API](https://developer.android.com/reference/android/media/audiofx/AcousticEchoCanceler)는 AEC를 `AudioRecord`의 세션 ID에 연결하며, 기기에 따라 기본 활성화될 수 있다고 설명한다. 따라서 CXR-L 콜백의 PCM에 폰의 AEC가 자동 적용된다고 볼 수 없다. 글라스 경로는 SDK/펌웨어가 우리 재생 경로까지 처리하는지 공급사 확인과 실측을 우선한다.

글라스의 잔류 에코가 문제라면 재생 참조 신호를 받는 소프트웨어 AEC를 별도 실험 후보로 검토한다. 예를 들어 [WebRTC APM API](https://webrtc.googlesource.com/src/+/1ecf29c1ce1119723da384aa998159ef9d1ce59f/modules/audio_processing/include/audio_processing.h)는 재생 방향 입력과 캡처 사이의 지연을 다룬다. 실제 렌더링 신호와 입력의 지연·클록 차이를 다뤄야 하므로 단순 함수 추가로 해결된다고 약속하지 않는다. AEC 구현을 무조건 마쳐야 이어폰으로 전환하는 것은 아니다. 효과·구현 비용·시연 일정을 보고 전환하며, 전환 기준 수치는 실측 후 정한다.

이어폰 대안의 목표 경로는 **글라스 마이크 → CXR-L → 폰 앱 → Core → 폰 앱 → 이어폰**이다. 이어폰 연결 후에도 입력이 글라스인지, 출력이 이어폰인지, 동시 수음과 끼어들기가 유지되는지 확인해야 한다. 글라스 입력을 유지할 수 없으면 이어폰/폰 마이크 전환은 별도 결정으로 남긴다. 이어폰 종류·연결 방식은 아직 정하지 않았으며, 유선/무선 중 실제 경로가 안정적인 구성을 실험으로 선택한다. 이어폰 해제 시에는 재생을 중단하고 출력 경로 확인 후 재개하도록 구현할 계획이다. 자동 스피커 전환으로 에코가 다시 생기는 것을 막기 위한 정책이며 아직 구현되지 않았다.

TTS 중 발화 제출을 막는 방식은 끼어들기를 포기하므로 최종 대응으로 채택하지 않는다. 이어폰 사용 역시 무에코 보장은 아니며, 같은 무발화 TTS/동시 발화 시험을 통과해야 한다.
