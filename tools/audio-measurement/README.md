# 글라스 음성 측정 도구

CXR-L 콜백의 도착 시각과 원본 PCM을 저장하고 PC에서 분석한다. 앱 본체·Core·VAD와 독립이며 측정이 끝나면 지워도 된다.
**글라스에서 실행한 결과는 아직 없다.** 시나리오(S0~S8)와 합격선은 Notion "Web → Native 전환 진척도" 3절에 있다.

| 파일 | 역할 | 쓰는 시나리오 |
| --- | --- | --- |
| `android/CallbackRecorder.kt` | 콜백 시각·크기·상태, PCM, 단계별 이벤트 저장 | 전부 |
| `android/CommentaryPlayer.kt` | 고정 해설 재생, 재생 구간과 출력 장치 통지 | S4, S5, S8 |
| `android/PhoneMicRecorder.kt` | 폰 내장 마이크와 샘플별 녹음 시각 저장 | S3, S2·S8 비교 |
| `android/InferenceLog.kt` | VAD 추론 한 번의 시간 저장 | 큐 상한 |
| `analyze.py` | 계산(Python 3.11, 추가 설치 없음) | 전부 |

## 1. 앱에 넣기

`android/*.kt`를 공식 샘플 앱(또는 글라스 어댑터)의 소스 폴더에 복사한다. 추가 의존성은 없다.
아래의 SDK 이름은 공식 샘플 v1.0.1 기준이므로 실제 버전에 맞춘다.

```kotlin
val dir = File(context.getExternalFilesDir(null), "measure")
val recorder = CallbackRecorder(
  dir, "S1_run1", SystemClock::elapsedRealtimeNanos,
  mapOf("phone" to Build.MODEL, "android" to Build.VERSION.RELEASE, "firmware" to "", "sdk" to "1.0.4", "volume" to "mid"),
)
var attempt = 0L

// 단계별 시각(S0): 각 콜백에서 호출한다.
recorder.event("auth_ok"); recorder.event("connected"); recorder.event("view_open")

// 수음
override fun onAudioReceived(data: ByteArray?, offset: Int, length: Int) {
  recorder.onAudio(attempt, data, offset, length) // 첫 줄. 다른 처리보다 먼저 부른다.
}
override fun onAudioStreamStateChanged(started: Boolean) = recorder.event("state", "$started")
override fun onAudioError(code: Int, info: String?) = recorder.event("error", "$code $info")

attempt++
recorder.event("start_called")
recorder.event("start_returned", "${link.startAudioStream(1)}")
// ... 측정 ...
link.stopAudioStream()
recorder.close() // 반드시 호출. 안 하면 events·meta 파일이 없다.
```

- `attempt`는 `startAudioStream`을 부를 때마다 1씩 올린다. 중지 뒤 늦게 온 콜백을 구분하려면 콜백을 등록할 때의 값을 잡아 둔다.
- 이름은 실행마다 바꾼다. 같은 이름이 있으면 덮어쓰지 않고 오류를 낸다.

재생(S4·S5)은 별도 스레드에서 한다. 앞뒤 20초는 수음만 한다.

```kotlin
val wav = assets.open("commentary-60s.wav").readBytes()
val player = CommentaryPlayer(wav.copyOfRange(44, wav.size), 24000) // analyze.py join으로 만든 WAV의 헤더는 44바이트
thread {
  Thread.sleep(20_000)
  player.play(
    times = 1, // S5는 10문장이 모두 겹치도록 2 이상
    onState = { recorder.playing = it },
    onRoute = { recorder.event("route", it) },
  )
  Thread.sleep(20_000)
}
```

박수(S3)는 글라스 수음과 동시에 폰 마이크를 켠다(`RECORD_AUDIO` 권한 필요).

```kotlin
val phone = PhoneMicRecorder(context, dir, "S3_run1_phone")
phone.start()
// 3초 간격으로 10번
phone.stop()
phone.error?.let { Log.e("measure", "폰 녹음 실패", it) }
```

추론 시간은 글라스 없이 폰만으로 잴 수 있다. 음성 모듈(#113)을 앱에 연결한 뒤 10초 이상의 PCM을 흘린다.

```kotlin
val log = InferenceLog(SystemClock::elapsedRealtimeNanos)
for (frame in Pcm16Framer().push(pcm)) log.measure { vad.process(Pcm16.toFloatSamples(frame)) }
log.save(File(dir, "infer_idle.csv"))
```

빈 루프는 실제 부하보다 빠를 수 있다. 최종 값은 재생·수음과 함께 `AudioInputQueue`의 작업 스레드에서 다시 잰다.

## 2. PC로 가져오기

```powershell
adb pull /sdcard/Android/data/<앱 패키지>/files/measure .runtime/measure
```

`adb`가 없으면 Android Studio의 Device Explorer에서 같은 폴더를 저장한다. 녹음에는 사람 목소리가 들어 있으므로 커밋하지 않는다(`.runtime/`은 제외됨).

## 3. 분석

```powershell
$m = "tools/audio-measurement/analyze.py"; $d = ".runtime/measure"
python -X utf8 $m events $d/S0_run1.events.csv
python -X utf8 $m infer  $d/infer_idle.csv
python -X utf8 $m stats  $d/S1_run1.csv --infer-csv $d/infer_idle.csv
python -X utf8 $m wav    $d/S2_run1.csv $d/S2_run1.wav
python -X utf8 $m clap   $d/S3_run1.csv $d/S3_run1_phone
python -X utf8 $m stats  $d/S4_mid_run1.csv
```

| 출력 | 뜻 |
| --- | --- |
| 조각 크기 | 콜백 한 번의 유효 바이트. 3,200이면 100ms 분량 |
| 도착 간격 | 콜백 사이 시간. 최대가 "최대 공백"이며 무수신 제한 시간의 근거 |
| 바이트 비율 | 실제로 흐른 시간만큼 음성이 왔는가. 1이면 16kHz 모노 16비트와 일치 |
| 밀림 폭 | 가장 빨리 온 때와 가장 늦게 온 때의 차이. 순간적인 몰림 |
| 밀림 추세 | 끝부분이 처음보다 얼마나 늦어졌나. 크면 지연이 쌓이는 중 |
| 큐 최댓값 | 이 도착 기록과 추론 시간이면 큐에 동시에 쌓이는 프레임 수. 상한의 근거 |
| 재생 구간별 | 재생 전·중·후의 간격·비율·소리 크기 비교 |

- `!!`로 시작하는 줄이 나오면 그 실행의 값을 쓰지 않거나 이유를 확인한다.
- 입력 시도가 여러 개(S7)면 `--attempt 2`처럼 고른다.
- 형식이 의심되면 `wav ... --rate 32000` 또는 `--channels 2`로 바꿔 들어 본다.
- VAD 완료 발화 수는 `wav`로 만든 파일을 audio-lab의 "파일 VAD 분석"에 넣어 센다.
- 박수 지연은 조각이 다 찰 때까지 기다린 시간을 포함한다. 글라스 쪽 잡음 감소가 박수를 지우면 짝지음 수가 줄어든다.

## 4. 고정 해설 WAV 만들기

자동 해설 3개를 합성해 잇는다. TTS를 3회 호출한다. 문장은 `apps/core/src/glance_core/rag/auto_commentaries.jsonl`의 759_27635, 760_85, 756_27554다.

```powershell
uv run --env-file apps/core/.env --project apps/core python -m glance_core.voice tts --text "<해설 문장>" --output .runtime/measurement-audio/1.wav
python -X utf8 $m join .runtime/measurement-audio/commentary-60s.wav .runtime/measurement-audio/1.wav .runtime/measurement-audio/2.wav .runtime/measurement-audio/3.wav
```

모든 조건에서 같은 파일을 쓴다. 다시 합성하면 길이와 억양이 달라진다.

## 5. 도구 검증

```powershell
cd tools/audio-measurement
python -X utf8 -m unittest test_analyze
```

합성 기록으로 계산을 확인한다. Kotlin 파일은 Android 14 API로 컴파일했고 `CallbackRecorder`·`InferenceLog`는 JVM에서 실행해 확인했다.
`PhoneMicRecorder`·`CommentaryPlayer`는 컴파일만 했으며 실제 폰에서 실행하지 않았다.
