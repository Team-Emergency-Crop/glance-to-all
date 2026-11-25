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

## 검증

Android SDK와 프로젝트 지정 JDK/Gradle이 있는 환경에서:

```powershell
cd apps/android
.\gradlew.bat :app:testDebugUnitTest :app:assembleDebug
```

`MicrophoneCaptureTest`는 가짜 녹음기와 실제 스레드를 사용한다. 시작/권한/읽기/소비자 예외,
준비 중 취소, 종료 중 재시작 차단, 이전 ID의 중지, 해제 순서와 정리 실패를 검사한다.
Android API 없이 실행할 수 있는 제어부 테스트이며 실제 AudioRecord/권한 UI 검증을 대신하지 않는다.

실기기에서는 새 설치의 권한 허용·거절·설정 변경, 연속 시작/중지, 화면 이탈 시 정리,
수음 중 권한 철회, 실제 PCM 레이트·채널·바이트 길이를 확인한다.
앱 백그라운드 전환·오디오 포커스 정책은 후속 통합에서 연결한다.

녹음 스레드는 [AudioRecord.READ_NON_BLOCKING](https://developer.android.com/reference/android/media/AudioRecord)을
사용하고 데이터가 없으면 중지 신호를 최대 10ms 기다린다. 장치의 시작/해제 호출이나
앱 콜백 자체가 멈추면 종료를 완료했다고 알리지 않으며, 그동안 재시작을 차단한다.
TTS 에코 억제/AEC, Rokid 동시 수음·재생과 이어폰 라우팅은 별도 실기기 검증 대상이다.
