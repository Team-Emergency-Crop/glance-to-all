# Voice · STT/TTS와 구절 파이프라인

`google-genai` SDK를 사용하는 Core 내부 비동기 어댑터입니다. 별도 음성 서버는 만들지 않습니다.
현재 MVP의 지원 범위는 한국어 질문과 한국어 해설입니다.
짧은 PCM16 mono WAV를 전사하고, 낭독 텍스트를 완성 WAV로 합성하는 경로를 준비했습니다.
로컬 HTTP 모의 응답 검증에 더해, 한국어 질문의 단발 STT 전사 반환과 짧은 한국어 문장의 TTS 실호출·WAV 생성·사용자 기본 청취를 확인했습니다.
TTS 음질·지연의 정량 평가와 STT의 정량 정확도·첫음절/말끝·지연은 추가 검증이 필요합니다.
텍스트 스트림을 구절로 묶는 `PhraseSplitter`·`iter_phrases`와 구절 생산자·TTS 소비자를 연결하는 `iter_speech`를 제공합니다.
파이프라인은 모의 TTS로 검증했고, 고정 한국어 텍스트의 실제 구절별 TTS 호출·WAV 생성·사용자 청취도 확인했습니다.
Core의 RAG·턴 관리·Web 전송은 `iter_streamed_speech(deltas, voice.stream_synthesize, ...)`로 연결합니다.
`stream_synthesize`는 Interactions API의 `stream=True`와 `audio/l16`을 사용하고, 24kHz 모노 PCM16을 WAV 조각으로 묶어 전달합니다. 첫 소리를 앞당기도록 구절의 첫 조각은 250ms, 이후는 1초입니다.
첫 WAV부터 기존 Web 큐로 재생하며 마지막 조각은 더 짧을 수 있습니다. iOS의 파일 사이 재생 간격은 실기기 검증이 필요합니다.
취소·입력 오류에는 진행 중 HTTP 스트림을 닫고, 일부 오디오를 전달한 뒤에는 키를 바꿔 같은 구절을 다시 합성하지 않습니다.

## 키와 환경 설정

Google AI Studio에서 Gemini API 프로젝트와 키 하나를 준비합니다. STT/TTS 전용 키를 따로 만들 필요는 없습니다.
무료 티어 여부와 모델별 실제 quota는 AI Studio에서 확인하세요. 모델명이 무료 사용을 강제하지는 않습니다.
공급자와 SDK의 자동 재시도는 사용하지 않습니다. `GEMINI_API_KEYS`에 여러 키를 설정하면 한도 오류 때 가용한 다음 키로 전환합니다. 모든 키가 한도에 도달하면 `RATE_LIMIT`으로 반환합니다. TTS 스트림에서 이미 음성을 전달한 뒤에는 같은 구절을 다른 키로 재합성하지 않습니다.

실제 값은 Git에서 제외되는 `apps/core/.env`에 작성합니다. `.env.example`은 설정 이름 참고용입니다.

```dotenv
GEMINI_API_KEY=발급한_키를_로컬에만_작성
# 여러 키를 사용할 때 설정. 비어 있으면 GEMINI_API_KEY 사용
GEMINI_API_KEYS=
VOICE_KEY_COOLDOWN_SECONDS=60
GEMINI_STT_MODEL=gemini-3.5-transcribe
GEMINI_STT_LANGUAGE=ko-KR
GEMINI_TTS_MODEL=gemini-3.8-flash-lite-tts
GEMINI_TTS_VOICE=Kore
VOICE_TIMEOUT_SECONDS=30
```

`PLAYBACK_END_GRACE_SECONDS`(선택, 기본 10, 0 초과 600 이하, 단위 초)는 턴 종료 후 Web의 재생 완료 신호(`playback_end`·`playback_abort`)를 기다리는 여유로, 남은 재생 길이에 더해 한계 시각을 정하며 이 시각까지 신호가 없으면 자동 해설이 다시 시작될 수 있다.

`TTS_FIRST_PHRASE_MIN_CHARS`(선택, 1 이상 `max_chars`(120) 미만의 정수)는 Core가 턴마다 첫 구절에만 적용하는 최소 글자 수(`PhraseSettings.first_min_chars`)이며, 이후 구절은 `min_chars`를 씁니다. 설정하지 않거나 빈 값·공백만 있는 값이면 경고 없이 첫 구절도 `min_chars`를 씁니다. 숫자가 아닌 값·범위를 벗어난 값은 경고 로그를 남기고 적용하지 않으며 기동은 계속합니다. 프로세스에서 한 번 읽으므로 변경하면 Core를 다시 시작해야 합니다. 호출부가 `phrase_settings`를 직접 넘기면 그 설정이 우선합니다.

저장소는 `.env`를 자동으로 읽지 않습니다. 아래 명령은 **프로젝트 루트 PowerShell**에서
`--env-file`로 이 파일을 명시적으로 읽습니다. `GEMINI_API_KEYS` 또는 `GEMINI_API_KEY`를 사용하며
다른 용도의 `GOOGLE_API_KEY`나 Vertex AI 설정으로 자동 전환하지 않습니다.

`GEMINI_STT_LANGUAGE=ko-KR`은 요청의 `transcription_config.language_codes`에 넣는 한국어 입력 힌트입니다.
비우거나 생략하면 자동 언어 감지로 요청합니다. 이는 결과의 감지 언어를 강제로 채우는 설정이 아니므로,
현재 `TranscriptResult.language`는 계속 null입니다. 설정 변경은 다음 CLI 실행부터 적용됩니다.

```powershell
uv sync --directory apps/core --locked
uv run --project apps/core --env-file apps/core/.env --locked python -m glance_core.voice check
```

`check`는 SDK 버전·키 설정 여부·입력 언어 힌트만 표시하며 키 값이나 실제 호출 결과를 출력하지 않습니다.
STT/TTS 명령을 명시적으로 실행할 때만 음성/텍스트를 Gemini에 전송합니다.

## 단발 API 확인

Web 오디오 실험실에서 다운로드한 WAV를 `.runtime/utterance.wav`에 두고 실행합니다.
STT는 PCM16 mono, 여유 구간을 포함한 최대 15초 입력을 받습니다. 입력 레이트는 파일 헤더에서 읽고
리샘플링하지 않습니다. 짧은 WAV를 요청 본문에 담으며 별도 Files API 업로드 객체는 만들지 않습니다.

```powershell
uv run --project apps/core --env-file apps/core/.env --locked python -m glance_core.voice stt .runtime/utterance.wav
uv run --project apps/core --env-file apps/core/.env --locked python -m glance_core.voice tts --text "이 유물은 어떤 재료로 만들었나요?" --output .runtime/tts.wav
```

STT는 전사 텍스트를 출력합니다. 비어 있는 전사는 빈 문자열로 유지하며 Core에서 후속 RAG 호출을 막아야 합니다.
언어와 confidence는 추정해서 만들지 않습니다. TTS는 실제 WAV 헤더에서 레이트·채널·길이를 확인해 반환하고,
출력 파일은 기존 파일과 다른 경로로 저장합니다. 생성 후 직접 들어 품질을 확인하세요.

## Core에서 호출할 경계

| 호출 | 입력 → 반환 |
| --- | --- |
| `AudioPayload.from_wav(wav_bytes)` | PCM16 mono WAV → 검증한 raw PCM·레이트·샘플 수 |
| `await GeminiVoice.transcribe(audio)` | `AudioPayload` → `TranscriptResult(text, language, provider_interaction_id)` |
| `await GeminiVoice.synthesize(text)` | 1~1,000자 낭독 텍스트 → `AudioFileResult` |
| `iter_speech(deltas, voice.synthesize, settings, queue_size=2)` | 비동기 텍스트 조각 → 순서대로 합성한 `SynthesizedPhrase` iterator |
| `await GeminiVoice.aclose()` | SDK 연결 정리. `async with` 종료 시에도 실행 |

`AudioFileResult`는 bytes와 `mime_type/container/encoding/sample_rate_hz/channels/sample_count/duration_ms`를 제공합니다.
공급자 interaction ID는 Core의 `turn_id`와 다른 값입니다. Core가 바깥에서 세션·턴·문맥과 반환값을 연결합니다.

```python
from glance_core.voice import AudioPayload, GeminiVoice, VoiceSettings

async def transcribe_wav(wav_bytes: bytes):
    audio = AudioPayload.from_wav(wav_bytes)
    async with GeminiVoice(VoiceSettings.from_env()) as voice:
        return await voice.transcribe(audio)
```

`VoiceError`의 `code/stage/message/retryable`을 Core의 오류 이벤트로 변환할 수 있습니다.
시간 초과·권한·모델 접근·호출 한도·포맷 오류를 구분하며 공급자 오류 원문은 공개하지 않습니다.
task 취소는 `CancelledError`로 전달합니다. Core는 취소 후 늦게 온 결과도 턴·문맥으로 검사해야 합니다.
Interactions는 `store=False`로 요청합니다. 이는 Google의 다른 데이터 처리 정책 전체를 끈다는 의미는 아닙니다.

SDK 2.31의 Interactions 경로는 `attempts=1`에도 재시도 1회를 설정하므로 이 경로의 retry 전략도 명시적으로 끕니다.
SDK를 바꿀 때 HTTP 429/503 응답에 요청이 한 번만 발생하는 회귀 검사를 유지하세요.

## 키 없이 검증

```powershell
uv run --project apps/core --locked python -m unittest discover -s apps/core/tests -v
```

실제 SDK의 직렬화와 `httpx.MockTransport`를 사용합니다. WAV 포맷/길이, 전사·출력 메타데이터,
오류·시간 초과·취소·중복 재시도 방지를 검사하며 실제 외부 API에는 연결하지 않습니다.
구절화와 생산자·소비자 검증도 이 명령에 포함됩니다. 파이프라인 테스트는 모의 합성 함수를 주입해 작업 중첩·큐 상한·순서·종료 처리를 확인합니다.
사용자 실행으로 확인한 STT 단발 반환은 제한된 기능 확인이며 정확도 측정 결과는 아닙니다.
STT 내용·첫음절/말끝, TTS 청취 품질과 지연은 별도로 측정합니다.

## 텍스트 구절화 · 스트리밍 첫 단계

`iter_phrases(deltas, settings)`는 Core가 전달할 비동기 문자열 iterator를 받아 TTS용 구절을 순서대로 반환합니다.
실제 RAG 연결 없이도 고정된 텍스트 조각으로 확인할 수 있으며, 이 함수 자체는 API나 TTS를 호출하지 않습니다.
`PhraseSplitter.feed()`·`flush()`는 시간 처리 없는 구절 분할 규칙만 따로 확인할 때 사용합니다.

| 설정 | 초기값 | 처리 |
| --- | --- | --- |
| `min_chars` | 20자 | 이 길이 이상인 문장부호 경계에서 구절 확정 |
| `max_chars` | 120자 | 길이 상한. 공백·쉼표 등을 우선하고, 없으면 상한에서 분할 |
| `max_wait_seconds` | 0.8초 | 미확정 텍스트의 대기 기한. 만료하면 짧은 구절도 확정 |
| `first_min_chars` | 없음(`min_chars` 사용) | 첫 구절에만 적용하는 최소 길이. Core에서는 `TTS_FIRST_PHRASE_MIN_CHARS`로 지정 |

이 값은 최적화 전 실험값입니다. 길이는 Python 문자열 문자 수 기준이며, 현재 TTS 입력 상한에 맞춰 최대 1,000자까지 설정합니다.
구절 앞뒤 공백은 제거합니다. 소수점·연속 문장부호·닫는 따옴표를 확인하기 위해 문장 끝에서는 다음 조각을 기다릴 수 있습니다.
대기 기한은 새 조각마다 연장하지 않습니다. 기한이 지나도 진행 중인 입력 읽기는 유지하며,
소비자 대기나 이벤트 루프 지연까지 포함한 실제 출력 시간의 상한을 보장하지는 않습니다.

정상 종료는 남은 텍스트를 확정하고, 입력 오류·취소는 미완성 잔여 텍스트를 버리고 전달합니다.
입력 읽기는 한 번에 하나이며 종료 시 진행 중인 읽기와 입력 iterator를 정리합니다.
중간에 반복을 끝내는 소비자는 `aclosing`으로 닫아야 합니다. 이 iterator를 다른 소비자와 동시에 공유하지 않습니다.

```python
import asyncio
from contextlib import aclosing
from glance_core.voice import PhraseSettings, iter_phrases

async def sample_deltas():
    for delta in ["첫 번째 해설", " 문장입니다. ", "두 번째 설명입니다."]:
        yield delta

async def main():
    settings = PhraseSettings(min_chars=8)
    async with aclosing(iter_phrases(sample_deltas(), settings)) as phrases:
        async for phrase in phrases:
            print(phrase)

asyncio.run(main())
```

구절화 검증은 `tests/test_phrases.py`에 있으며 위 unittest 명령에 함께 포함됩니다.

## 구절 생산자·TTS 소비자

`iter_streamed_speech`는 `pipeline.py`에서 구절 생산자를 별도 비동기 task로 실행합니다.
생산자는 입력을 읽고 `iter_phrases`로 확정한 구절을 큐에 넣습니다. 소비자는 큐에서 하나씩 꺼내 합성합니다.
한 구절의 TTS 응답을 기다리는 동안 생산자는 다음 텍스트를 읽고 구절화할 수 있습니다.

```mermaid
flowchart LR
    Input["텍스트 delta"] --> Producer["생산자 · iter_phrases"]
    Producer --> Queue["대기 구절 큐 · 기본 2개"]
    Queue --> TTS["소비자 · 구절별 스트리밍 TTS 하나씩"]
    TTS --> Output["WAV 청크 반환 · 첫 250ms, 이후 1초"]
```

`queue_size`는 1 이상의 정수이며, 기본값 2는 대기 구절 수의 상한입니다. 큐가 차면 생산자가 삽입을 기다립니다.
합성 중 구절, 삽입 대기 중 구절, 생산자 내부의 현재 delta·구절 목록·미완성 텍스트와 공급자 버퍼는 이 상한에 포함되지 않습니다.
완성 오디오를 쌓는 별도 큐는 두지 않으며, 호출부가 다음 결과를 요청해야 다음 구절의 합성을 시작합니다.

각 결과는 `SynthesizedPhrase(index, text, audio)`이며, `audio`는 기존 `AudioFileResult`와 같은 완성 WAV입니다.
`index`는 iterator마다 0부터 시작하는 오디오 청크 번호입니다. Core는 현재 턴인지 확인한 후 별도 `chunk_seq`로 Web에 전송합니다.
`iter_speech`는 구절별 단발 합성을 유지하는 호환 경로입니다. Core의 `iter_streamed_speech`는 구절별 요청 안에서도 완성 WAV 청크를 받을 때마다 전달하며, `index`는 구절 수가 아닌 오디오 청크 순서입니다.

정상 입력 종료는 마지막 짧은 구절과 큐의 구절까지 순서대로 합성합니다.
입력 오류·TTS 오류·취소를 관찰하면 남은 구절을 버리고 진행 중 입력 읽기·합성을 정리한 뒤 오류를 전달합니다.
중간에 반복을 끝낼 때도 `aclosing`으로 닫아야 합니다. 주입한 TTS 클라이언트의 종료는 호출부가 관리합니다.

아래는 실제 TTS를 사용하는 호출부 예시입니다. `consume_audio`에는 Core가 제공하는 전송 또는 저장 함수를 넘깁니다.
Core는 같은 경계에서 RAG 텍스트와 현재 턴의 Web 전송을 연결합니다.

```python
from contextlib import aclosing
from glance_core.voice import GeminiVoice, PhraseSettings, VoiceSettings, iter_streamed_speech

async def generate_answer_audio(deltas, consume_audio):
    async with GeminiVoice(VoiceSettings.from_env()) as voice:
        stream = iter_streamed_speech(deltas, voice.stream_synthesize, PhraseSettings(), queue_size=2)
        async with aclosing(stream) as speech:
            async for result in speech:
                await consume_audio(result)
```

작업 중첩·유한 큐·오류·취소 검증은 `tests/test_pipeline.py`에 있습니다.
모의 TTS 검증은 실제 API의 속도 개선이나 브라우저 재생 지연을 측정한 결과가 아닙니다.
Core의 음성 턴은 RAG 텍스트·구절별 스트리밍 TTS·WAV 전송·턴 취소를 연결하며, Web과 AIUI는 같은 WAV 계약을 사용합니다.
공급자의 오디오 청크는 `stream_synthesize()`가 받아 첫 250ms·이후 1초 WAV로 전달합니다.
일반 PCM 질문은 발화 종료 후 STT를 호출합니다. Web 후보 발화의 선택적 `candidate_draft`는 중간 PCM 스냅샷으로 STT를 먼저 요청하는 경로이며, 연속 입력 STT 스트리밍과는 다릅니다.
Core의 세션·턴·취소 책임은 [아키텍처](../../../../../docs/architecture.md)를 참고합니다.

공식 문서: [API 키](https://ai.google.dev/gemini-api/docs/api-key),
[전사](https://ai.google.dev/gemini-api/docs/transcribe),
[인라인 음성](https://ai.google.dev/gemini-api/docs/audio#pass-audio-data-inline),
[TTS](https://ai.google.dev/gemini-api/docs/speech-generation),
[요금](https://ai.google.dev/gemini-api/docs/pricing),
[호출 한도](https://ai.google.dev/gemini-api/docs/rate-limits).
