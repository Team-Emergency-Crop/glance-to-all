# Android Audio 사전 구현

스켈레톤 없이 검증할 수 있는 **16kHz mono PCM16LE 입력 처리**다. Android·CXR-L·VAD 런타임 의존성이 없는 Kotlin/JVM 모듈이며, 마이크 입력과 VAD 판단은 나중에 연결한다. 앱이나 Maven 배포 프로젝트는 만들지 않는다.

팀의 Kotlin + CXR-L 1.0.4 + Hi Rokid + CustomView, minSdk 31 방향을 전제로 한다. 이 모듈의 빌드 성공이 해당 SDK·기기의 지원이나 호환성 검증을 뜻하지 않는다. 초기 Audio 흐름에는 글라스 버튼·IMU가 필요하지 않다.

## 실행

JDK 17을 준비한다. 첫 실행은 Gradle·Kotlin·JUnit을 내려받는다. Android Studio·Android SDK·실기기·API 키는 필요 없다.

```powershell
cd modules/audio-processing
.\gradlew.bat test
```

macOS/Linux에서는 `sh gradlew test`를 쓴다. 결과는 `build/reports/tests/test/index.html`에서 확인한다. 테스트는 합성 PCM과 가짜 VAD 경계만 쓰며 외부 음성 API를 호출하지 않는다.

Windows의 현재 한글 사용자 경로에서 JDK 21은 `GradleWorkerMain` 로딩에 실패했고, JDK 17에서는 테스트 실행이 가능했다. 같은 오류가 나면 `JAVA_HOME`을 설치된 JDK 17 경로로 지정하고 다시 실행한다. 개인 JDK 경로는 빌드 파일에 저장하지 않는다.

## 함수가 연결되는 순서

```text
스마트폰 또는 CXR-L에서 확인/변환한 16kHz mono PCM16LE
  → Pcm16Framer.push(data, offset, length)
  → 512샘플(32ms) 프레임별로 Pcm16.toFloatSamples(frame)
  → 추후 연결할 VAD 모델의 판단
  → UtteranceBuffer.begin / append / confirm / finish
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

다음 코드는 호출 순서 예시이며 **실제 DeviceAdapter·VAD·서버 API 정의가 아니다**. 입력 경로의 샘플레이트·채널·인코딩을 확인하고 필요한 변환을 한 뒤 이 모듈을 호출한다. VAD가 이전 프레임의 시작을 뒤늦게 알려주는 라이브러리라면 해당 라이브러리의 프레임/버퍼 계약에 맞춘 별도 연결이 필요하다.

```kotlin
// PCM 프레임 한 개마다, 같은 직렬 처리 흐름에서:
// 1. VAD 모델에 Pcm16.toFloatSamples(frame)을 전달한다.
// 2. 이 프레임에서 후보가 시작되면 buffer.begin()을 먼저 호출한다.
val overflow = buffer.append(frame)
// overflow가 있으면: 열어 둔 서버 입력을 닫고 VAD를 초기화한 뒤,
// 현재 프레임의 나머지 시작/확정/종료 이벤트를 무시하고 다음 프레임으로 넘어간다.
// 3. overflow가 없고 최소 발화 조건을 충족했으면 buffer.confirm().
//    true일 때 일반 speech_start 또는 해설 보류용 candidate_start를 선택한다.
// 4. VAD 종료 시 buffer.finish()의 non-null PCM만 제출한다.
// 5. 짧은 오탐은 buffer.cancel().
```

상한 초과 시 실제로 열어 둔 입력 경로에 맞춰 닫는다. 일반 경로는 `speech_misfire`, 후보 경로는 `candidate_cancel`을 사용한다. `wasConfirmed`는 로컬 VAD 확정 상태일 뿐, 서버가 입력을 수락했다는 증거는 아니다. 발화 ID·서버 전송 성공 여부는 호출부가 소유한다. 상한 이벤트를 받은 호출부는 VAD 내부 상태를 초기화하고 해당 프레임의 나머지 VAD 콜백을 억제해야 한다. `IDLE`로 돌아온 버퍼만으로는 같은 프레임의 새 begin이나 과거 종료 이벤트를 구별할 수 없다. 캡처 자체는 유지하며 다음 PCM 프레임은 정상 처리한다.

클래스는 thread-safe하지 않다. SDK 콜백, VAD 처리, 종료를 한 직렬 처리 흐름으로 연결해야 한다. 콜백 배열을 비동기 큐에 넘기려면 그 시점에 유효 구간을 복사한다. 큐에는 상한이 필요하다. 이전 캡처 시도의 늦은 콜백은 **모듈 호출 전에** 시도 ID로 버린다. 취소 뒤 도착한 바이트가 새 캡처로 섞이지 않도록 하는 책임은 어댑터에 있다. 추론 모델의 내부 상태도 입력 재시작 시 별도로 초기화한다.

## 검증 범위

테스트는 임의/홀수 청크 경계와 offset, 버퍼 재사용, signed PCM 변환, 다른 WAV reader로 헤더·내용 확인, 800ms 앞 여유, 짧은 오탐, 확정 중복, 반복 상한 후 즉시 복구, 취소·다음 발화 복구, 전체 입력 흐름을 확인한다. 취소 테스트는 IDLE의 앞 여유 삭제와 진행 발화 삭제를 나누고, 중간 finish가 결함을 가리지 않도록 한다. 모델 추론 없이 경계를 직접 주입하므로 VAD 정확도나 기존 vad-web과의 완전한 동작 동등성 시험은 아니다.

이번 단계에는 스마트폰 AudioRecord, CXR-L 1.0.4 연결·인증, CustomView, 네이티브 VAD 모델, 재생 큐, Core WebSocket, 후보 선행 STT, AEC가 없다. 입력 기반 처리를 먼저 검증한 다음 실제 스켈레톤에 붙인다.

## 스켈레톤 통합

`src/main/kotlin/glance/audio`를 스켈레톤의 Audio 패키지로 옮기거나, 같은 Gradle 프로젝트의 Kotlin/JVM 하위 모듈로 포함할 수 있다. 독립 실행용 settings/wrapper는 그때 중복 유지하지 않는다. Kotlin 플러그인 버전도 스켈레톤의 공용 버전에 맞춘다. 임의의 DeviceAdapter 인터페이스나 Android applicationId를 선점하지 않는다.

## 팀 공유용

Audio는 버튼·IMU에 의존하지 않는 PCM 입력 기반부터 별도 브랜치에서 준비한다. 공용 연결과 실제 DeviceAdapter는 스켈레톤을 따른다. 우선 프레임 조립·앞 여유·발화 상한/폐기를 합성 데이터로 검증하고 이후 스마트폰 입력, VAD, 재생을 붙인다. 글라스에서는 CustomView 수음·안경 스피커 동시 재생·우리 TTS의 AEC를 별도로 확인한다. 스마트폰 입력에 적용한 Android AEC가 CXR-L 콜백에도 적용된다고 가정하지 않는다.

참고: [현재 오디오–Core 계약](../../docs/audio-core-handoff.md), [현재 Web VAD 설정](../../apps/web/src/vad/settings.ts), [Core 이벤트 정본](../../apps/core/src/glance_core/api/events.py).
