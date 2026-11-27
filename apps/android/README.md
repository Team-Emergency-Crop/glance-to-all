# Android 마이크 연결

`SmartphoneAdapter`는 폰에서 16kHz mono PCM16LE를 수음한다. `SessionScreen`의 세션 시작은
`RECORD_AUDIO` 권한을 요청하고, 거절하면 시작 상태로 전환하지 않는다.
현재 화면은 main에 들어온 임시 마이크·재생 확인 화면이다. 권한 허용 후 폰 마이크를 시작하고
수음 바이트 수를 기록하며 신호음을 재생한다. 실제 시작·오류·종료 이벤트를 메인 스레드에서
받아 표시하고, 종료 중에는 재시작을 막는다. 화면 이탈 시 어댑터를 해제한다.
AudioInputQueue/VAD/Core 연결과 실제 대화·TTS 재생 흐름은 아직 구현되지 않았다.

## 호출 계약

- 앱이 재사용하지 않는 `attemptId: Long`을 만들고 현재 시도로 저장한 뒤
  `startMic(attemptId, onFrame)`을 호출한다. 이벤트는 메서드 반환 전에도 올 수 있다.
- 반환값 `true`는 요청 수락이다. 실제 시작은 `onMicStarted(attemptId, format)`이며 첫 PCM보다 먼저 온다.
  시작 실패는 `onMicError` 후 `onMicStopped`로 끝난다.
- 반환값 `false`이면 다른 시도가 정리 중이거나 어댑터가 해제/정리 실패한 상태다.
  새 녹음은 만들지 않으며 해당 요청의 이벤트도 오지 않는다.
- `stopMic(attemptId)`는 기다리지 않고 중지만 요청한다. 이전 ID의 지연된 요청은 무시한다.
  진행 중인 수음/콜백이 끝나고 녹음기를 해제한 뒤 `onMicStopped`를 한 번 보낸다.
  이 시점 전에는 새 시작을 받지 않는다.
- 마이크 오류는 `onMicError(attemptId, error)`로 전달한다. 일반 장치 오류의 `onError`와 구분한다.
  종료 이벤트에 `cleanupError`가 있으면 안전한 해제를 보장할 수 없으므로 해당 어댑터는 재시작을 차단한다.
  앱도 자동으로 다른 어댑터를 만들어 재시도하지 않는다.
- 리스너는 시도 시작 시 고정된다. 앱은 이벤트를 같은 직렬 실행 흐름으로 넘기고,
  ID가 현재 시도와 다른 이벤트를 버린다. UI는 메인 스레드에서 갱신한다.
- `onFrame`은 가변 길이의 독립된 배열을 받는다. 입력 큐에 넣고 빠르게 반환한다.
  VAD 추론이나 네트워크 작업으로 이 콜백을 막으면 종료도 지연된다.
- `release()`는 영구 종료 요청이다. 진행 중 입력이 있으면 같은 종료 이벤트를 기다린다.

`AudioInputSession`과 연결할 때는 `onMicError`에서 해당 시도를 `fail`/중지 처리하고,
마이크 종료뿐 아니라 입력 큐 소비 작업과 VAD 해제까지 끝난 뒤 `session.stopped`를 호출한다.
`onMicStopped`만 보고 VAD/큐 정리 전에 새 입력을 시작하지 않는다.

## 폰 재생

`SmartphoneAdapter`는 `AudioPlayback`의 단일 작업 스레드에서 AudioTrack 생성·재생·쓰기·정리를 실행한다.
`playAudio`는 mono PCM16LE 배열을 복사해 예약하며 반환은 실제 청취 완료를 의미하지 않는다.
8–96kHz와 짝수 바이트 길이를 검사하고, 같은 레이트의 연속 요청은 출력 장치를 재사용한다.
레이트 변경은 이전 출력을 정리하고 새 장치를 만든다. 이전 장치에 남은 소리를 끝까지 기다리는 기능은 없다.

- `stopPlayback`은 진행 중·대기 중 요청을 무효화하고 바로 반환한다. 작업 스레드가 쓰기를 벗어나
  pause·flush·release를 순서대로 실행한 뒤, 중지 이후에 받은 요청은 새 장치에서 처리한다.
- `release`는 새 요청을 영구 차단한다. 중복 release와 이후 play/stop 호출은 무시한다.
- [AudioTrack.WRITE_NON_BLOCKING](https://developer.android.com/reference/android/media/AudioTrack)을 사용한다.
  0 반환은 버퍼가 가득 찬 정상 상황일 수 있으므로 최대 10ms 기다린 뒤 재시도하고, 중지 요청은 대기를 깨운다.
  장치 생성·play·정리 자체가 멈추면 종료 시간은 보장하지 않는다.
- 생성·재생·쓰기 실패는 같은 세대의 대기 요청을 버리고 정리한 뒤 기존 `onError`로 알린다.
  정리 중 한 호출이 실패해도 나머지 정리를 시도하며, 정리 실패 시 해당 어댑터의 새 재생은 영구 차단한다.
  오류 콜백이 예외를 던져도 정리를 방해하지 않는다.
- 실제 재생 종료 이벤트, AudioReceiver 연결, pause/resume, Core의 playback_end/abort 전송은 별도 연결이다.
  현재 `onError`에는 turn ID가 없으므로 새 턴/이전 턴 오류를 구분하는 통합 계약으로 사용하면 안 된다.
- 미해결: 스트리밍 AudioTrack은 써 넣은 양이 시작 기준(기본값은 버퍼 용량, 여기서는 약 0.5초)에 닿아야
  소리를 내기 시작한다. Core의 첫 TTS 조각은 250ms이므로 다음 조각이 올 때까지 첫 소리가 늦어지고,
  전체가 0.5초 미만인 음성은 재생되지 않을 수 있다. `setStartThresholdInFrames`(API 31)로 기준을 낮출지는
  아래 계측 측정 결과를 보고 정한다. 기준을 너무 낮추면 조각 사이에 끊김이 생길 수 있다.

## 검증

Android SDK와 프로젝트 지정 JDK/Gradle이 있는 환경에서:

```powershell
cd apps/android
.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug
```

`MicrophoneCaptureTest`는 가짜 녹음기와 실제 스레드를 사용한다. 시작/권한/읽기/소비자 예외,
준비 중 취소, 종료 중 재시작 차단, 이전 ID의 중지, 해제 순서와 정리 실패를 검사한다.
Android API 없이 실행할 수 있는 제어부 테스트이며 실제 AudioRecord/권한 UI 검증을 대신하지 않는다.

`AudioPlaybackTest`는 가짜 출력 장치와 실제 작업 스레드로 부분 쓰기·0 반환·생성/재생/쓰기 실패,
중지·해제 경쟁, 대기 요청 폐기, 정리 실패, 입력 배열 복사, 레이트 변경과 콜백 실패를 검사한다.
실제 AudioTrack 호출과 APK 빌드·청취 완료를 검증하는 테스트는 아니다.

### 재생 시작 계측 측정

`PlaybackStartProbeTest`(androidTest)는 폰 어댑터와 같은 AudioTrack(24kHz)에 100·250·450ms 무음 조각
하나만 쓰고, 1.5초 동안 재생 위치가 움직이는지 기본 시작 기준과 20ms 기준에서 각각 기록한다.
버퍼를 가득 채운 기준 행이 시작되지 않을 때만 실패하며, 짧은 조각의 시작 여부는 판정하지 않고 logcat에 남긴다.
USB 디버깅을 켠 폰이나 API 31 이상 에뮬레이터를 `adb devices`에서 확인한 뒤 실행한다.

```powershell
cd apps/android
.\gradlew.bat :app:connectedDebugAndroidTest "-Pandroid.testInstrumentationRunnerArguments.class=com.gta.glance.device.PlaybackStartProbeTest"
adb logcat -d -s PlaybackStartProbe
```

`started_ms=none`이면 해당 조각만으로는 1.5초 안에 재생이 시작되지 않은 것이다.
에뮬레이터의 오디오 경로는 실제 폰과 버퍼·지연이 다르므로 최종 판단은 폰 결과로 한다.

실기기에서는 새 설치의 권한 허용·거절·설정 변경, 연속 시작/중지, 화면 이탈 시 정리,
수음 중 권한 철회, 실제 PCM 레이트·채널·바이트 길이를 확인한다.
앱 백그라운드 전환·오디오 포커스 정책은 후속 통합에서 연결한다.

녹음 스레드는 [AudioRecord.READ_NON_BLOCKING](https://developer.android.com/reference/android/media/AudioRecord)을
사용하고 데이터가 없으면 중지 신호를 최대 10ms 기다린다. 장치의 시작/해제 호출이나
앱 콜백 자체가 멈추면 종료를 완료했다고 알리지 않으며, 그동안 재시작을 차단한다.
TTS 에코 억제/AEC, Rokid 동시 수음·재생과 이어폰 라우팅은 별도 실기기 검증 대상이다.
