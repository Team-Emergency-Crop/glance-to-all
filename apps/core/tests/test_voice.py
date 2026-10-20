"""실제 SDK 직렬화와 로컬 HTTP 모의 응답을 검증한다. API 키·외부 호출 불필요."""

import asyncio
import base64
from io import BytesIO
import json
import os
import unittest
from unittest.mock import patch
import wave

from google import genai
from google.genai import types
import httpx

from glance_core.voice import AudioPayload, GeminiVoice, VoiceError, VoiceSettings
from glance_core.voice.audio import read_pcm16_wav


def wav_bytes(*, rate=16000, channels=1, width=2, frames=1600):
    target = BytesIO()
    with wave.open(target, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(bytes(frames * channels * width))
    return target.getvalue()


def response_with(content):
    return {
        "id": "test-interaction",
        "status": "completed",
        "steps": [{"type": "model_output", "content": [content]}],
    }


class AudioTests(unittest.TestCase):
    def test_pcm_wav_round_trip_preserves_actual_rate(self):
        pcm = b"\x00\x80\xff\x7f" * 400
        audio = AudioPayload(pcm, 24000)
        loaded = AudioPayload.from_wav(audio.to_wav())
        self.assertEqual(loaded, audio)
        self.assertEqual(loaded.sample_count, 800)
        self.assertAlmostEqual(loaded.duration_ms, 1000 * 800 / 24000)

    def test_invalid_pcm_and_rate_are_rejected(self):
        for data, rate, channels in [(b"", 16000, 1), (b"x", 16000, 1), (b"xx", 0, 1), (b"xx", True, 1), (b"xx", 16000, 2)]:
            with self.subTest(data=data, rate=rate, channels=channels), self.assertRaises(VoiceError):
                AudioPayload(data, rate, channels)

    def test_fifteen_second_limit_uses_sample_count(self):
        AudioPayload(bytes(16000 * 2 * 15), 16000)
        with self.assertRaises(VoiceError) as raised:
            AudioPayload(bytes(16000 * 2 * 15 + 2), 16000)
        self.assertEqual(raised.exception.code, "AUDIO_TOO_LONG")

    def test_invalid_wav_formats_are_rejected(self):
        for data in [b"not a wav", wav_bytes(channels=2), wav_bytes(width=1), wav_bytes()[:-2], wav_bytes(frames=0)]:
            with self.subTest(size=len(data)), self.assertRaises(VoiceError):
                AudioPayload.from_wav(data)

    def test_missing_key_and_invalid_timeout_are_rejected(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(VoiceError) as raised:
            VoiceSettings.from_env()
        self.assertEqual(raised.exception.code, "VOICE_NOT_CONFIGURED")
        for value in ["nan", "0", "-1", "infinity", "not-a-number"]:
            with self.subTest(value=value), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "VOICE_TIMEOUT_SECONDS": value}), self.assertRaises(VoiceError):
                VoiceSettings.from_env()

    def test_settings_repr_does_not_include_key(self):
        settings = VoiceSettings(api_key="test-key")
        self.assertNotIn("test-key", repr(settings))

    def test_stt_language_environment_hint_and_auto_detection(self):
        for value, expected in [(None, None), ("", None), ("  ", None), (" ko-KR ", "ko-KR")]:
            env = {"GEMINI_API_KEY": "test-key"}
            if value is not None:
                env["GEMINI_STT_LANGUAGE"] = value
            with self.subTest(value=value), patch.dict(os.environ, env, clear=True):
                self.assertEqual(VoiceSettings.from_env().stt_language, expected)


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.reply = response_with({"type": "text", "text": "이 유물은 무엇인가요?"})
        self.status = 200
        self.delay = None
        self.transport_error = None
        self.started = asyncio.Event()

        async def handle(request):
            body = json.loads(request.content)
            self.requests.append(body)
            self.started.set()
            # 실제 TTS API에서 확인한 요청 옵션 거부를 모의 서버에도 반영한다.
            if "delivery" in body.get("response_format", {}):
                return httpx.Response(400, json={"error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "Audio delivery mode is not supported.",
                }})
            if self.transport_error is not None:
                raise self.transport_error
            if self.delay is not None:
                await self.delay.wait()
            return httpx.Response(self.status, json=self.reply)

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.client = genai.Client(
            vertexai=False,
            api_key="test-key",
            http_options=types.HttpOptions(
                base_url="https://voice-test.invalid/v1beta",
                httpx_async_client=http_client,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self.voice = GeminiVoice(VoiceSettings(api_key="test-key", timeout_seconds=10), client=self.client)
        self.audio = AudioPayload.from_wav(wav_bytes())

    async def asyncTearDown(self):
        await self.voice.aclose()

    async def test_stt_sends_real_wav_and_returns_trimmed_text(self):
        self.reply = response_with({"type": "text", "text": "  이 유물은 무엇인가요?  "})
        result = await self.voice.transcribe(self.audio)
        self.assertEqual(result.text, "이 유물은 무엇인가요?")
        self.assertIsNone(result.language)
        self.assertEqual(result.provider_interaction_id, "test-interaction")
        body = self.requests[0]
        self.assertEqual(body["model"], "gemini-3.5-transcribe")
        self.assertFalse(body["store"])
        self.assertFalse(body["stream"])
        self.assertEqual(body["generation_config"]["transcription_config"]["language_codes"], [])
        content = body["input"][0]["content"][0]
        pcm, rate, channels, _ = read_pcm16_wav(base64.b64decode(content["data"]), stage="input")
        self.assertEqual((pcm, rate, channels), (self.audio.data, 16000, 1))

    async def test_korean_hint_is_sent_without_inventing_detected_language(self):
        settings = VoiceSettings(api_key="test-key", stt_language="ko-KR")
        with patch.object(self.voice, "settings", settings):
            result = await self.voice.transcribe(self.audio)
        hint = self.requests[0]["generation_config"]["transcription_config"]["language_codes"]
        self.assertEqual(hint, ["ko-KR"])
        self.assertIsNone(result.language)

    async def test_empty_transcript_is_not_invented(self):
        self.reply = response_with({"type": "text", "text": " \n "})
        result = await self.voice.transcribe(self.audio)
        self.assertEqual(result.text, "")

    async def test_tts_preserves_actual_wav_metadata(self):
        for rate in [16000, 24000]:
            with self.subTest(rate=rate):
                data = wav_bytes(rate=rate, frames=rate // 10)
                self.reply = response_with({"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(data).decode(), "sample_rate": rate, "channels": 1})
                result = await self.voice.synthesize("이 유물은 조선 시대에 만들어졌습니다.")
                self.assertEqual(result.data, data)
                self.assertEqual(result.sample_rate_hz, rate)
                self.assertEqual(result.duration_ms, 100)
        body = self.requests[0]
        self.assertEqual(body["model"], "gemini-3.8-flash-lite-tts")
        self.assertEqual(body["response_format"]["mime_type"], "audio/wav")
        self.assertEqual(body["generation_config"]["speech_config"][0]["voice"], "Kore")

    async def test_invalid_text_is_rejected_before_request(self):
        for text in [None, " \n ", "x" * 1001]:
            with self.subTest(text_type=type(text).__name__), self.assertRaises(VoiceError):
                await self.voice.synthesize(text)
        self.assertFalse(self.requests)

    async def test_tts_rejects_wrong_mime_and_missing_audio(self):
        for content in [{"type": "text", "text": "no audio"}, {"type": "audio", "mime_type": "audio/mp3", "data": "AAAA"}]:
            self.reply = response_with(content)
            with self.subTest(content_type=content["type"]), self.assertRaises(VoiceError) as raised:
                await self.voice.synthesize("테스트")
            self.assertEqual(raised.exception.code, "AUDIO_FORMAT_MISMATCH")

    async def test_tts_rejects_truncated_wav_and_metadata_mismatch(self):
        for data, rate in [(wav_bytes()[:-2], 16000), (wav_bytes(rate=16000), 24000)]:
            self.reply = response_with({"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(data).decode(), "sample_rate": rate})
            with self.subTest(rate=rate), self.assertRaises(VoiceError) as raised:
                await self.voice.synthesize("테스트")
            self.assertEqual(raised.exception.code, "AUDIO_FORMAT_MISMATCH")

    async def test_rate_limit_is_not_retried_and_raw_error_is_hidden(self):
        self.status = 429
        self.reply = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "private-request-body test-key"}}
        with self.assertRaises(VoiceError) as raised:
            await self.voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "RATE_LIMIT")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn("test-key", str(raised.exception))
        self.assertNotIn("private-request-body", str(raised.exception))

    async def test_access_and_model_errors(self):
        for status, code in [(403, "API_ACCESS_DENIED"), (404, "MODEL_UNAVAILABLE")]:
            self.status = status
            self.reply = {"error": {"code": status, "message": "provider details"}}
            with self.subTest(status=status), self.assertRaises(VoiceError) as raised:
                await self.voice.transcribe(self.audio)
            self.assertEqual(raised.exception.code, code)

    async def test_server_error_is_not_retried(self):
        self.status = 503
        self.reply = {"error": {"code": 503, "message": "provider details"}}
        with self.assertRaises(VoiceError) as raised:
            await self.voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "PROVIDER_ERROR")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(len(self.requests), 1)

    async def test_sdk_timeout_and_network_error_are_normalized(self):
        for error, code in [(httpx.ReadTimeout("timeout"), "STT_TIMEOUT"), (httpx.ConnectError("offline"), "NETWORK_ERROR")]:
            self.transport_error = error
            with self.subTest(code=code), self.assertRaises(VoiceError) as raised:
                await self.voice.transcribe(self.audio)
            self.assertEqual(raised.exception.code, code)

    async def test_timeout_is_normalized(self):
        self.delay = asyncio.Event()
        settings = VoiceSettings(api_key="test-key", timeout_seconds=0.03)
        with patch.object(self.voice, "settings", settings), self.assertRaises(VoiceError) as raised:
            await self.voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "STT_TIMEOUT")

    async def test_task_cancellation_is_propagated(self):
        self.delay = asyncio.Event()
        operation = asyncio.create_task(self.voice.transcribe(self.audio))
        await self.started.wait()
        operation.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await operation

    async def test_failed_interaction_is_not_a_success(self):
        self.reply = {"id": "test-interaction", "status": "failed"}
        with self.assertRaises(VoiceError) as raised:
            await self.voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "PROVIDER_RESPONSE_INVALID")

    async def test_closed_adapter_does_not_make_request(self):
        await self.voice.aclose()
        with self.assertRaises(VoiceError) as raised:
            await self.voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "VOICE_CLOSED")
        self.assertFalse(self.requests)


if __name__ == "__main__":
    unittest.main()
